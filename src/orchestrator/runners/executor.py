"""Agent executor - spawns and runs agents for runs.

This module bridges the gap between starting a run and actually executing
an agent to process tasks. When a run is started via the API, the executor
creates the appropriate agent and runs it in the background.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from enum import Enum
from pathlib import Path
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from sqlalchemy.orm.exc import StaleDataError

from orchestrator.runners.interface import AgentRunner
from orchestrator.runners.errors import (
    AgentExecutionError,
    AgentRateLimitError,
)
from orchestrator.runners.types import BroadcastCallback, ExecutionContext
from orchestrator.config.enums import (
    AgentRunnerType,
    GateType,
    RunStatus,
    TaskStatus,
)
from orchestrator.workflow import (
    NoTaskReason,
    resolve_no_task_action,
)
from orchestrator.runners.execution.attempt_store import AttemptStore
from orchestrator.runners.execution.event_broadcaster import EventBroadcaster
from orchestrator.runners.execution.output_batcher import OutputBatcher
from orchestrator.runners.execution.phase_handler import PhaseHandler
from orchestrator.runners.health_check import (
    DEFAULT_HEALTH_CHECK_COMMAND,
    HealthCheckCommandResult,
    format_health_check_failure,
    format_health_check_timeout,
    parse_health_check_command,
)
from orchestrator.workflow import InvalidTransitionError
from orchestrator.workflow import ArtifactRegistry, SummaryCache, TaskContextBuilder
from orchestrator.workflow import generate_builder_prompt
from orchestrator.git import (
    SeedStaleness,
    classify_seed_staleness,
    get_head_commit,
    reset_worktree_changes,
    resolve_branch_sha,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from orchestrator.runners.runtime.monitor import AgentRunnerMonitor
    from orchestrator.config.global_config import GlobalConfig
    from orchestrator.state.models import Run, StepState, TaskState
    from orchestrator.workflow.locks import LockManager
    from orchestrator.workflow.service import WorkflowService

logger = logging.getLogger(__name__)

# Re-exports for backward compatibility
__all__ = [
    "AgentRunnerExecutor",
    "DEFAULT_HEALTH_CHECK_COMMAND",
    "HealthCheckCommandResult",
    "NoTaskReason",
    "format_health_check_failure",
    "format_health_check_timeout",
    "parse_health_check_command",
    "resolve_no_task_action",
]

HealthCheckRunner = Callable[[str, str], Awaitable[HealthCheckCommandResult]]


class SeedAction(str, Enum):
    """Policy decision for seeding a fresh worktree given seed staleness."""

    PROCEED = "proceed"
    """Seed silently — no discrepancy worth logging (SHAs match or unknown)."""

    PROCEED_WARN = "proceed_warn"
    """Seed, but log a warning first (branch advanced, indeterminate ancestry,
    or a stale base explicitly overridden via allow_stale_base)."""

    REFUSE = "refuse"
    """Refuse to seed: the clone is behind what run creation saw (stale base)."""


def decide_seed_action(staleness: SeedStaleness, *, allow_stale_base: bool) -> SeedAction:
    """Map a seed-staleness classification to a worktree-seeding policy decision.

    Pure decision function (no I/O) so the stale-base refusal policy can be
    unit tested independently of the executor/service/git plumbing that
    surrounds it.

    | staleness  | allow_stale_base | action        |
    |------------|------------------|---------------|
    | MATCH      | any              | PROCEED       |
    | ADVANCED   | any              | PROCEED_WARN  |
    | UNRELATED  | any              | PROCEED_WARN  |
    | STALE      | False            | REFUSE        |
    | STALE      | True             | PROCEED_WARN  |
    """
    if staleness == SeedStaleness.MATCH:
        return SeedAction.PROCEED
    if staleness == SeedStaleness.STALE and not allow_stale_base:
        return SeedAction.REFUSE
    return SeedAction.PROCEED_WARN


def resolve_verifier_config(
    agent_runner_config: dict[str, Any],
    verifier_model: str | None,
    *,
    task_has_profile: bool = False,
) -> dict[str, Any]:
    """Build the effective agent runner config for the verifier phase.

    If *verifier_model* is set (pinned at run creation), it overrides the
    ``model`` key in *agent_runner_config*. Profile-resolved models take
    precedence: when *task_has_profile* is True, *agent_runner_config*
    already reflects the task's profile→model mapping (resolved upstream)
    and the run-level *verifier_model* is ignored. This keeps mechanical
    oversight tasks (e.g. summarizer→haiku) on their cheap model even when
    the user pinned a larger sonnet/opus verifier at run creation.
    Otherwise *agent_runner_config* is returned as-is (shallow copy).
    """
    config = dict(agent_runner_config)
    if task_has_profile:
        return config
    if verifier_model is not None:
        config["model"] = verifier_model
    return config


async def _subprocess_health_check_runner(
    command: str,
    project_dir: str,
) -> HealthCheckCommandResult:
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None,
        lambda: subprocess.run(
            command,
            shell=True,
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=300,
        ),
    )
    return HealthCheckCommandResult(
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )


class AgentRunnerExecutor:
    """Executes agents for runs in the background.

    This class is responsible for:
    1. Creating the appropriate agent based on agent_runner_type
    2. Running the agent in a background task
    3. Handling callbacks to update workflow state
    4. Persisting agent metadata (PID, etc.) for liveness detection
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        global_config: GlobalConfig | None = None,
        lock_manager: LockManager | None = None,
        runner_monitor: AgentRunnerMonitor | None = None,
        connection_manager: BroadcastCallback | None = None,
        api_base_url: str | None = None,
        service_factory: Callable[[AsyncSession], Awaitable[WorkflowService]] | None = None,
        health_check_runner: HealthCheckRunner | None = None,
        *,
        spawn_agents: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._global_config = global_config
        self._lock_manager = lock_manager
        self._connection_manager = connection_manager
        # Derive from config if not explicitly provided
        if api_base_url is None and global_config is not None:
            api_base_url = f"http://localhost:{global_config.server.port}"
        self._api_base_url = api_base_url or "http://localhost:8000"
        self._spawn_agents = spawn_agents
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        # Heartbeat timestamps updated by the executor loop each iteration.
        # Survives within a process lifetime — the sweeper checks these to
        # distinguish "executor alive but between PIDs" from "executor gone".
        self._heartbeats: dict[str, datetime] = {}
        # How long without a heartbeat before the sweeper considers a run stale.
        self.heartbeat_stale_seconds: float = 120.0
        # Agent monitor is lazy-initialized if not provided, to avoid circular import
        self._runner_monitor = runner_monitor
        self._lazy_runner_monitor_init = runner_monitor is None

        self._service_factory = service_factory
        self._health_check_runner = health_check_runner or _subprocess_health_check_runner

        # Extracted sub-components
        self._attempt_store = AttemptStore(session_factory)
        self._broadcaster = EventBroadcaster(session_factory, connection_manager)
        self._output_batcher = OutputBatcher(
            session_factory=session_factory,
            connection_manager=connection_manager,
        )
        self._phase_handler = PhaseHandler(
            self._attempt_store,
            self._broadcaster,
            self._api_base_url,
            self._output_batcher,
        )

    def set_service_factory(
        self, factory: Callable[[AsyncSession], Awaitable[WorkflowService]]
    ) -> None:
        """Replace the WorkflowService factory.

        Called from the app lifespan after the shared factory is built so that
        the executor uses the same construction path as request handlers and the
        signal consumer.
        """
        self._service_factory = factory

    async def _append_task_log(self, run_id: str, task_id: str, lines: list[str]) -> None:
        """Persist lightweight log lines for tasks that do not stream agent output directly."""
        if not lines:
            return
        await self._attempt_store.store_attempt_output(run_id, task_id, lines)

    async def _get_runner_monitor(self) -> AgentRunnerMonitor | None:
        """Lazy-initialize agent monitor if not provided."""
        if self._runner_monitor is not None:
            return self._runner_monitor

        if not self._lazy_runner_monitor_init:
            return None

        # Lazy init - create monitor instance with session_factory and lock_manager
        try:
            from orchestrator.runners.runtime.monitor import AgentRunnerMonitor

            self._runner_monitor = AgentRunnerMonitor(
                self._session_factory,
                self._global_config,
                lock_manager=self._lock_manager,
            )
            self._lazy_runner_monitor_init = False
            return self._runner_monitor
        except Exception as e:
            logger.warning(f"Failed to initialize agent monitor: {e}")
            return None

    async def _create_service(self, session: AsyncSession) -> WorkflowService:
        """Create a WorkflowService for the given session via the injected factory."""
        return await self._service_factory(session)  # type: ignore[misc]

    @staticmethod
    def _is_worktree_dirty(project_dir: str) -> bool:
        """Check if the worktree has uncommitted changes."""
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=project_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return bool(result.stdout.strip())
        except Exception:
            return False

    @staticmethod
    def reset_worktree(project_dir: str) -> None:
        """Discard all uncommitted changes in the worktree."""
        reset_worktree_changes(project_dir)

    async def _run_project_health_check(self, project_dir: str) -> str | None:
        """Run the project test suite before the first task attempt.

        Reads .task-world/config.yaml for test_command. Falls back to the
        convention default. Returns None on success/skip, or an error message
        if the tests fail.
        """
        import yaml

        config_path = Path(project_dir) / ".task-world" / "config.yaml"
        # Worktrees don't have .task-world/ (it's untracked). Fall back to the
        # main worktree's config so worktree runs use the same health check.
        if not config_path.exists():
            git_file = Path(project_dir) / ".git"
            if git_file.is_file():
                # Git worktree: .git is a file containing "gitdir: <path>"
                # The commondir points to the main repo's .git directory.
                try:
                    gitdir = git_file.read_text().strip().removeprefix("gitdir: ")
                    commondir_file = Path(gitdir) / "commondir"
                    if commondir_file.exists():
                        commondir = (Path(gitdir) / commondir_file.read_text().strip()).resolve()
                        main_root = commondir.parent  # .git's parent is repo root
                        candidate = main_root / ".task-world" / "config.yaml"
                        if candidate.exists():
                            config_path = candidate
                except Exception:
                    pass  # Fall through to default
        test_command: str | None = DEFAULT_HEALTH_CHECK_COMMAND

        if config_path.exists():
            try:
                with open(config_path) as f:
                    config_data = yaml.safe_load(f)
                test_command = parse_health_check_command(config_data)
            except Exception as e:
                logger.warning(f"Health check: failed to read {config_path}: {e}")

        if test_command is None:
            logger.info("Health check: test_command is null, skipping")
            return None

        logger.info(f"Health check: running '{test_command}' in {project_dir}")
        try:
            result = await self._health_check_runner(test_command, project_dir)
            if result.returncode != 0:
                return format_health_check_failure(
                    test_command,
                    result.returncode,
                    result.stdout,
                    result.stderr,
                )
            logger.info("Health check: tests passed")
            return None
        except subprocess.TimeoutExpired:
            return format_health_check_timeout(test_command)
        except Exception as e:
            logger.warning(f"Health check: unexpected error: {e}")
            return f"Pre-run health check error: {e}\nCommand: {test_command}"

    def _resolve_routine_source_dir(self, run: "Run") -> str | None:
        """Re-derive routine_source_dir from routine_id for the recovery path.

        Called by ``setup_and_spawn`` when the transient field is not set
        (e.g., after server restart).  Scans the configured routine dirs.
        """
        if not run.routine_id or self._global_config is None:
            return None

        routine_dir_paths = self._global_config.routines.dirs
        if not routine_dir_paths:
            return None

        from orchestrator.config import RoutineSource, discover_routines

        dirs = [(Path(d), RoutineSource.LOCAL) for d in routine_dir_paths]
        for routine in discover_routines(dirs):
            if routine.config.id == run.routine_id and isinstance(routine.path, Path):
                return str(routine.path.parent)
        return None

    def _copy_routine_files(self, run: "Run", repo_path: Path, worktree_path: Path) -> None:
        """Copy routine-adjacent files into the worktree.

        Handles both LOCAL routines (filesystem copy via routine_source_dir)
        and PROJECT routines (git-based copy via routine_path + routine_commit).
        """
        run_id = run.id
        try:
            from orchestrator.runners.scaffolding.routine_files import (
                copy_routine_files_git,
                copy_routine_files_local,
            )

            result = None
            if run.routine_source_dir:
                result = copy_routine_files_local(
                    source_dir=Path(run.routine_source_dir),
                    worktree_path=worktree_path,
                )
            elif run.routine_path and run.routine_commit:
                result = copy_routine_files_git(
                    repo_path=repo_path,
                    routine_path=run.routine_path,
                    routine_commit=run.routine_commit,
                    worktree_path=worktree_path,
                )

            if result and result.files_copied > 0:
                logger.info(
                    f"Run {run_id}: copied {result.files_copied} routine "
                    f"files to {result.target_path}"
                )
            elif result:
                logger.debug(f"Run {run_id}: no routine files to copy")
        except Exception as e:
            # Routine file copy is optional — log but don't fail the run
            logger.warning(f"Run {run_id}: routine files copy failed: {e}")

    async def _pause_for_worktree_setup_failure(
        self,
        service: WorkflowService,
        run_id: str,
        detail: str,
    ) -> None:
        """Pause a run whose worktree could not be prepared for agent execution."""
        message = f"Worktree setup failed before agent spawn: {detail}"
        logger.warning("Run %s: %s", run_id, message)
        try:
            await service.apply_pause_run(
                run_id,
                reason="worktree_setup_failed",
                error_detail=message,
            )
        except Exception:
            logger.exception("Run %s: failed to pause after worktree setup failure", run_id)

    async def start_run_with_agent(self, run_id: str, service: WorkflowService) -> Run:
        """Start a run and spawn the appropriate agent.

        This method:
        1. Creates or reuses a git worktree if enabled
        2. Starts the run (changes status to ACTIVE)
        3. Spawns the agent in a background task
        4. Returns immediately while agent works

        Args:
            run_id: The run to start
            service: The workflow service (for the initial start_run call)

        Returns:
            The started run
        """
        prepared = await self.prepare_worktree(run_id, service=service)
        if not prepared:
            async with self._session_factory() as session:
                fresh_service = await self._create_service(session)
                return await fresh_service.get_run(run_id)

        await service.apply_start_run(run_id)
        if self._spawn_agents:
            await self.setup_and_spawn(run_id)
        return await service.get_run(run_id)

    async def prepare_worktree(
        self,
        run_id: str,
        *,
        service: WorkflowService | None = None,
        reset_worktree: bool = False,
    ) -> bool:
        """Create or recover a required run worktree before the run becomes ACTIVE."""
        if service is not None:
            return await self._prepare_worktree_with_service(
                run_id,
                service,
                reset_worktree=reset_worktree,
            )
        async with self._session_factory() as session:
            service = await self._create_service(session)
            return await self._prepare_worktree_with_service(
                run_id,
                service,
                reset_worktree=reset_worktree,
            )

    async def _prepare_worktree_with_service(
        self,
        run_id: str,
        service: WorkflowService,
        *,
        reset_worktree: bool = False,
    ) -> bool:
        run = await service.get_run(run_id)

        if not run.worktree_enabled or not run.source_branch:
            return True

        if run.worktree_path:
            worktree_path = Path(run.worktree_path)
            if reset_worktree:
                return await self._reset_existing_worktree_for_resume(
                    run_id,
                    service,
                    reset_worktree=reset_worktree,
                )
            if self._global_config is None and worktree_path.exists():
                return await self._reset_existing_worktree_for_resume(
                    run_id,
                    service,
                    reset_worktree=reset_worktree,
                )
            if (worktree_path / ".git").exists():
                return await self._reset_existing_worktree_for_resume(
                    run_id,
                    service,
                    reset_worktree=reset_worktree,
                )

        if self._global_config is None:
            if not self._spawn_agents:
                return True
            await service.fail_worktree_creation(run_id, "global_config is not available")
            return False

        from orchestrator.git.worktree import WorktreeManager

        repos_dir = self._global_config.paths.get_repos_path()
        worktrees_dir = self._global_config.paths.get_worktrees_path()
        repo_path = repos_dir / run.repo_name

        if not repo_path.is_dir():
            if not self._spawn_agents:
                return True
            await service.request_worktree_creation(run_id, run.repo_name, run.source_branch)
            await service.fail_worktree_creation(
                run_id,
                f"repo {run.repo_name} not found at {repo_path}",
            )
            return False

        await service.request_worktree_creation(run_id, run.repo_name, run.source_branch)

        actual_seed_sha = resolve_branch_sha(repo_path, run.source_branch)
        staleness = classify_seed_staleness(repo_path, run.intended_seed_sha, actual_seed_sha)
        allow_stale_base = bool(run.config.get("allow_stale_base"))
        seed_action = decide_seed_action(staleness, allow_stale_base=allow_stale_base)

        if seed_action == SeedAction.REFUSE:
            reason = (
                "stale_seed_base: run "
                f"{run_id} was created against {run.repo_name}/{run.source_branch}="
                f"{run.intended_seed_sha}, but the repo's current head is "
                f"{actual_seed_sha}, which is BEHIND the intended seed SHA. Seeding "
                "now would silently drop commits the run creator expected to be "
                "included. Set config.allow_stale_base=true to override."
            )
            logger.warning("Run %s: refusing stale-base worktree seed. %s", run_id, reason)
            await service.fail_worktree_creation(run_id, reason)
            return False

        if seed_action == SeedAction.PROCEED_WARN:
            logger.warning(
                "Run %s: seed staleness=%s intended_seed_sha=%s actual_sha=%s "
                "repo=%s branch=%s allow_stale_base=%s",
                run_id,
                staleness.value,
                run.intended_seed_sha,
                actual_seed_sha,
                run.repo_name,
                run.source_branch,
                allow_stale_base,
            )

        try:
            wt_mgr = WorktreeManager(
                repo_path,
                worktrees_dir,
                server_port=self._global_config.server.port,
                worktree_base_port=self._global_config.server.worktree_base_port,
            )
            wt_info = wt_mgr.ensure_exists(run.id, run.source_branch, run.worktree_path)
            run = await service.set_worktree_path(
                run_id,
                str(wt_info.path),
                source_branch_sha=wt_info.commit,
            )
            logger.info(
                f"Run {run_id}: prepared worktree at {wt_info.path} (branch={wt_info.branch})"
            )

            if not run.routine_source_dir:
                run.routine_source_dir = self._resolve_routine_source_dir(run)
            self._copy_routine_files(run, repo_path, wt_info.path)
            return await self._reset_existing_worktree_for_resume(
                run_id,
                service,
                reset_worktree=reset_worktree,
            )
        except Exception as e:
            await service.fail_worktree_creation(run_id, str(e))
            return False

    async def _reset_existing_worktree_for_resume(
        self,
        run_id: str,
        service: WorkflowService,
        *,
        reset_worktree: bool,
    ) -> bool:
        """Discard uncommitted work for reset-worktree resumes before activation."""
        if not reset_worktree:
            return True

        run = await service.get_run(run_id)
        if not run.worktree_path:
            return True

        head_before = get_head_commit(Path(run.worktree_path))
        try:
            await service.request_worktree_reset(
                run_id,
                worktree_path=run.worktree_path,
                reset_type="resume_uncommitted",
                head_before=head_before,
                reason="resume_strategy=reset_worktree",
            )
            result = reset_worktree_changes(Path(run.worktree_path))
            await service.complete_worktree_reset(
                run_id,
                worktree_path=run.worktree_path,
                reset_type="resume_uncommitted",
                head_before=result.head_before,
                head_after=result.head_after,
                reason="resume_strategy=reset_worktree",
            )
            logger.info("Run %s: reset uncommitted worktree changes before resume", run_id)
            return True
        except Exception as e:
            await service.fail_worktree_reset(
                run_id,
                worktree_path=run.worktree_path,
                reset_type="resume_uncommitted",
                error=str(e),
                head_before=head_before,
                reason="resume_strategy=reset_worktree",
            )
            return False

    async def _spawn_agent_for_run(self, run: Run) -> None:
        """Spawn the configured managed agent loop for an active run."""
        run_id = run.id
        agent_runner_type = run.agent_runner_type
        if agent_runner_type in (
            AgentRunnerType.CLI_SUBPROCESS,
            AgentRunnerType.OPENHANDS_LOCAL,
            AgentRunnerType.OPENHANDS_DOCKER,
            AgentRunnerType.CODEX_SERVER,
        ):
            assert agent_runner_type is not None  # Type narrowing for pyright
            # Clear stale PID so the health monitor treats the agent as
            # "not yet spawned" until the new subprocess registers its PID.
            # Without this, the monitor finds the old dead PID and immediately
            # pauses the run again after resume.
            agent_runner_config = {k: v for k, v in run.agent_runner_config.items() if k != "pid"}
            if "pid" in run.agent_runner_config:
                await self._attempt_store.persist_agent_metadata(run_id, {"pid": None})
            task = asyncio.create_task(
                self._run_agent_loop(run_id, agent_runner_type, agent_runner_config)
            )
            task.add_done_callback(lambda t: self._on_agent_loop_done(run_id, t))
            self._running_tasks[run_id] = task
            logger.info(f"Run {run_id}: spawned {agent_runner_type.value} agent in background")

    async def setup_and_spawn(self, run_id: str) -> None:
        """Spawn an agent for an ACTIVE run after required worktree setup.

        Called by the signal consumer (via workflow_runner) after RUN_START or RESUME
        has already been applied. Worktree creation happens before ACTIVE.
        """
        async with self._session_factory() as session:
            service = await self._create_service(session)
            run = await service.get_run(run_id)

            if run.worktree_enabled and run.source_branch and run.worktree_path is None:
                if not self._spawn_agents:
                    logger.info(
                        "Run %s: worktree not prepared while agent spawning is disabled; "
                        "leaving run active",
                        run_id,
                    )
                    return
                await self._pause_for_worktree_setup_failure(
                    service,
                    run_id,
                    "required worktree_path was not set before ACTIVE",
                )
                return

            if self._spawn_agents:
                await self._spawn_agent_for_run(run)

    async def _monitor_agent_health(
        self, run_id: str, agent_runner_type: AgentRunnerType, check_interval: float = 30.0
    ) -> None:
        """Background task to periodically check if the agent is still alive.

        If the agent is found to be dead, transitions the run to PAUSED.
        """
        monitor = await self._get_runner_monitor()
        if not monitor:
            logger.debug(f"Run {run_id}: agent health monitor not available, skipping checks")
            return

        try:
            while True:
                await asyncio.sleep(check_interval)

                try:
                    async with self._session_factory() as session:
                        from orchestrator.db import RunRepository

                        repo = RunRepository(session)
                        run = await repo.get(run_id)

                        # Check if run is still active
                        if run.status != RunStatus.ACTIVE:
                            logger.debug(
                                f"Run {run_id}: run is {run.status}, stopping health monitor"
                            )
                            break

                        # Check if agent is still alive
                        agent_alive = await monitor.check_agent_alive(run)
                        if not agent_alive:
                            logger.warning(
                                f"Run {run_id}: agent {agent_runner_type.value} is no longer alive, "
                                f"transitioning to PAUSED"
                            )
                            await monitor.on_agent_died(
                                run_id=run_id,
                                agent_runner_type=agent_runner_type,
                                reason="agent_health_check_failed",
                            )
                            break
                except Exception as e:
                    logger.warning(f"Run {run_id}: agent health check failed: {e}")
                    # Continue checking, don't break on transient errors
        except asyncio.CancelledError:
            logger.debug(f"Run {run_id}: agent health monitor cancelled")
        except Exception as e:
            logger.warning(f"Run {run_id}: unexpected error in agent health monitor: {e}")

    async def _run_agent_loop(
        self,
        run_id: str,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
    ) -> None:
        """Thin delegator: creates a RunWorkflow and awaits its run() method.

        The execution loop itself now lives in RunWorkflow._run_loop() so that
        RunWorkflow is the single owner of run execution and can manage the
        active-workflow registry for signal routing.
        """
        from orchestrator.workflow import RunWorkflow
        from orchestrator.workflow import ExecutorCallbacks

        callbacks = ExecutorCallbacks(
            session_factory=self._session_factory,
            create_service=self._create_service,
            monitor_agent_health=self._monitor_agent_health,
            heartbeat=self.heartbeat,
            find_next_task=self._find_next_task,
            broadcaster=self._broadcaster,
            prepare_codex_config=self._prepare_codex_config,
            execute_task=self._execute_task,
            attempt_store=self._attempt_store,
            running_tasks=self._running_tasks,
            heartbeats=self._heartbeats,
        )
        workflow = RunWorkflow(
            run_id,
            agent_runner_type,
            agent_runner_config,
            callbacks=callbacks,
        )
        await workflow.run()

    def _is_step_gate_satisfied(self, run: Run, step: StepState) -> bool:
        """Check if a step's human_approval gate is satisfied.

        Returns True if the step has no human_approval gate, or if the gate
        has been approved. Returns False if the gate requires approval and
        no approval has been recorded yet.
        """
        from orchestrator.config.models import RoutineConfig

        if run.routine_embedded is None:
            return True

        routine_config = RoutineConfig.model_validate(run.routine_embedded)
        for step_config in routine_config.steps:
            if step_config.id == step.config_id:
                if (
                    step_config.gate is not None
                    and step_config.gate.type == GateType.HUMAN_APPROVAL
                    and step.human_approval is None
                ):
                    return False
                break
        return True

    def _find_next_task(self, run: Run) -> tuple[TaskState | None, NoTaskReason | None]:
        """Find the next task to execute.

        Looks for tasks in the current actionable step only.
        The executor must never start tasks from future steps while an earlier
        step is still active (for example, waiting on human clarification).
        It may skip over already-completed steps if current_step_index lags.

        Looks for tasks in PENDING, BUILDING, or VERIFYING status.
        VERIFYING tasks need to be completed (via complete_verification)
        before the loop can move on.

        Returns:
            A tuple of (task, reason). If a task is found, returns (task, None).
            If no task is found, returns (None, reason) explaining why.
        """
        step_index = run.current_step_index

        # Be resilient to stale indices by skipping already-completed steps.
        while step_index < len(run.steps) and run.steps[step_index].completed:
            step_index += 1

        if step_index >= len(run.steps):
            return (None, NoTaskReason.ALL_COMPLETE)

        step = run.steps[step_index]

        # If the step is waiting on human input, do not move to future steps.
        if any(task.status == TaskStatus.PENDING_USER_ACTION for task in step.tasks):
            return (None, NoTaskReason.PENDING_USER_ACTION)

        for task in step.tasks:
            # Skip child tasks — they are managed by the fan-out executor
            if task.parent_task_id is not None:
                continue
            # FAN_OUT_RUNNING tasks need to be returned so the executor can
            # re-enter _execute_fan_out (which handles existing children).
            # This is critical for resuming fan-out after a pause.
            if task.status in (
                TaskStatus.PENDING,
                TaskStatus.BUILDING,
                TaskStatus.VERIFYING,
                TaskStatus.RECOVERING,
                TaskStatus.FAN_OUT_RUNNING,
            ):
                if not self._is_step_gate_satisfied(run, step):
                    return (None, NoTaskReason.BLOCKED_BY_GATE)
                return (task, None)
        return (None, NoTaskReason.NO_ACTIONABLE_TASKS)

    async def _execute_task(
        self,
        run: Run,
        task_state: TaskState,
        service: WorkflowService,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        summary_cache: SummaryCache | None = None,
        session: "AsyncSession | None" = None,
    ) -> None:
        """Execute the agent for a single task.

        Handles both BUILDING and VERIFYING phases:
        - PENDING/BUILDING: Run the builder agent, then submit for verification
        - VERIFYING: Complete verification (for tasks with no rubric, auto-complete)
        """
        from orchestrator.config.models import RoutineConfig

        # Get routine config
        if run.routine_embedded is None:
            raise AgentExecutionError(
                agent_runner_type.value, "Cannot execute task without routine config"
            )

        routine_config = RoutineConfig.model_validate(run.routine_embedded)

        # Find the task config and step context
        # First, find which step contains this task to disambiguate config lookup
        step_config_id: str | None = None
        for step in run.steps:
            for task in step.tasks:
                if task.id == task_state.id:
                    step_config_id = step.config_id
                    break
            if step_config_id is not None:
                break

        task_config = None
        step_context: str | None = None
        step_id: str | None = None
        available_tools: list[str] | None = None
        mcp_servers: list[Any] | None = None
        for step in routine_config.steps:
            if step_config_id is not None and step.id != step_config_id:
                continue
            for task in step.tasks:
                if task.id == task_state.config_id:
                    task_config = task
                    step_context = step.step_context
                    step_id = step.id
                    available_tools = (
                        task.available_tools
                        if task.available_tools is not None
                        else step.available_tools
                    )
                    mcp_servers = (
                        task.mcp_servers if task.mcp_servers is not None else step.mcp_servers
                    )
                    break
            if task_config is not None:
                break

        if task_config is None:
            raise AgentExecutionError(
                agent_runner_type.value, f"Task config not found: {task_state.config_id}"
            )

        # Resolve artifact-backed variables before either phase so builder and
        # verifier receive the same task contract.  The verifier gets this
        # resolved map without any builder transcript or prior-attempt data.
        run_config = dict(run.config)
        if task_state.status == TaskStatus.VERIFYING or (
            task_state.status in (TaskStatus.PENDING, TaskStatus.BUILDING)
            and task_config.script is None
            and task_config.fan_out is None
        ):
            run_config = await self._resolve_task_prompt_config(run, task_config, summary_cache)

        # Only intercept fan-out/script for initial execution, not for
        # verification or recovery — those should fall through to their
        # dedicated handlers below.
        if task_state.status not in (TaskStatus.VERIFYING, TaskStatus.RECOVERING):
            # Script tasks: run the script directly instead of spawning an agent
            if task_config.script is not None:
                logger.info(
                    f"Run {run.id}: task {task_state.id} is a script task, "
                    f"executing via service.execute_script_task()"
                )
                await service.execute_script_task(run.id, task_state.id)
                return

            # Fan-out tasks: expand and execute children in parallel
            if task_config.fan_out is not None:
                if task_state.status == TaskStatus.PENDING:
                    await service.start_task(run.id, task_state.id)
                    run = await service.get_run(run.id)
                    task_state = await service.get_task(run.id, task_state.id)
                logger.info(
                    f"Run {run.id}: task {task_state.id} is a fan-out task, "
                    f"executing via _execute_fan_out()"
                )
                await self._execute_fan_out(
                    run,
                    task_state,
                    task_config,
                    service,
                    agent_runner_type,
                    agent_runner_config,
                    step_context=step_context,
                    step_id=step_id,
                    available_tools=available_tools,
                    mcp_servers=mcp_servers,
                    summary_cache=summary_cache,
                    session=session,
                )
                return

        # Apply profile-based model resolution when the task has a profile assigned.
        # Resolution order: agent runner model defaults (DB) -> agent_runner_config model -> None
        if task_config.profile is not None and session is not None:
            from sqlalchemy import select as sa_select

            from orchestrator.config.enums import ModelProfile
            from orchestrator.db import AgentRunnerModelProfileDefaultModel
            from orchestrator.runners.detection.profile_resolution import resolve_model_for_profile

            rows = (
                (
                    await session.execute(
                        sa_select(AgentRunnerModelProfileDefaultModel).where(
                            AgentRunnerModelProfileDefaultModel.runner_type
                            == agent_runner_type.value
                        )
                    )
                )
                .scalars()
                .all()
            )
            profile_defaults: dict[str, str] = {
                row.profile: row.model
                for row in rows
                if row.profile in {p.value for p in ModelProfile}
            }
            resolved_model = resolve_model_for_profile(
                task_config.profile,
                profile_defaults,
                fallback_model=agent_runner_config.get("model"),
            )
            if resolved_model is not None and resolved_model != agent_runner_config.get("model"):
                logger.debug(
                    f"Task {task_state.id}: resolved model '{resolved_model}' "
                    f"from profile '{task_config.profile.value}'"
                )
                agent_runner_config = {**agent_runner_config, "model": resolved_model}

        phase = self._phase_for_task_status(task_state.status)

        # Handle VERIFYING phase
        if task_state.status == TaskStatus.VERIFYING:
            await self._handle_verification(
                run,
                task_state,
                task_config,
                service,
                agent_runner_type,
                agent_runner_config,
                step_id=step_id,
                step_context=step_context,
                run_config=run_config,
                available_tools=available_tools,
                mcp_servers=mcp_servers,
            )
            return

        # Handle RECOVERING phase - use stored recovery prompt
        if task_state.status == TaskStatus.RECOVERING:
            await self._handle_recovery(
                run,
                task_state,
                service,
                agent_runner_type,
                agent_runner_config,
                step_id=step_id,
                available_tools=available_tools,
                mcp_servers=mcp_servers,
            )
            return

        # Handle PENDING/BUILDING phase
        # Start the task if pending
        if task_state.status == TaskStatus.PENDING:
            await service.start_task(run.id, task_state.id)

        # Create the agent (pass run_id for death detection)
        agent = self._create_agent(agent_runner_type, agent_runner_config, run.id, phase=phase)

        # Build the context - worktree_path is required for agent execution
        if not run.worktree_path:
            raise AgentExecutionError(
                agent_runner_type=agent_runner_type.value,
                message="Cannot run agent without worktree_path set on run",
            )
        working_dir = run.worktree_path

        # Resolve clarifications artifact path if configured
        from orchestrator.workflow import (
            ClarificationValidationError,
            decisions_from_config,
            resolve_worktree_artifact_path,
        )

        clarifications_path: str | None = None
        if routine_config.clarifications is not None and run.worktree_path:
            try:
                clar_artifact = resolve_worktree_artifact_path(
                    Path(run.worktree_path),
                    routine_config.clarifications.artifact_path,
                    run.config,
                )
            except ClarificationValidationError:
                logger.warning(
                    "Run %s: ignoring unsafe clarifications artifact path %r",
                    run.id,
                    routine_config.clarifications.artifact_path,
                )
            else:
                if clar_artifact.exists():
                    clarifications_path = str(clar_artifact)

        # Reconstruct compressed decisions from persisted run.config
        decisions = decisions_from_config(run.config, task_id=task_state.id)

        prompt = generate_builder_prompt(
            task_config,
            task_state,
            run_config,
            step_context=step_context,
            clarifications_path=clarifications_path,
            decisions=decisions,
        )
        # Include both ID and description so agent can use the ID for callbacks
        requirements = [f"{item.req_id}: {item.desc}" for item in task_state.checklist]
        # Also build a map from description to ID for fuzzy matching
        req_desc_to_id = {item.desc.lower().strip(): item.req_id for item in task_state.checklist}

        expected_run_branch = f"orchestrator/run-{run.id}"

        context = ExecutionContext(
            run_id=run.id,
            task_id=task_state.id,
            working_dir=working_dir,
            prompt=f"{prompt.system}\n\n{prompt.user}",
            requirements=requirements,
            api_base_url=self._api_base_url,
            step_id=step_id,
            expected_git_branch=expected_run_branch,
            available_tools=available_tools,
            mcp_servers=mcp_servers,
            work_mode=task_config.work_mode,
        )

        await self._phase_handler.execute_phase(
            phase="building",
            run=run,
            task_state=task_state,
            service=service,
            agent=agent,
            context=context,
            req_desc_to_id=req_desc_to_id,
            agent_runner_type_value=agent_runner_type.value,
            session=session,
        )

    async def _resolve_task_prompt_config(
        self,
        run: Run,
        task_config: Any,
        summary_cache: SummaryCache | None,
    ) -> dict[str, Any]:
        """Resolve run and artifact context shared by builder and verifier prompts."""
        run_config = dict(run.config)
        if task_config.context_from and run.worktree_path:
            context_builder = TaskContextBuilder(
                ArtifactRegistry(), worktree_path=Path(run.worktree_path)
            )
            artifact_context = await context_builder.build_context(
                run_id=run.id,
                context_sources=task_config.context_from,
                variables=run.config,
                summary_cache=summary_cache,
            )
            run_config.update(artifact_context)
            run_config.update({f"context.{key}": value for key, value in artifact_context.items()})
        return run_config

    async def _execute_fan_out(
        self,
        run: Run,
        parent_task: TaskState,
        task_config: Any,  # TaskConfig from config/models.py
        service: WorkflowService,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        step_context: str | None = None,
        step_id: str | None = None,
        available_tools: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        summary_cache: SummaryCache | None = None,
        session: "AsyncSession | None" = None,
    ) -> None:
        """Execute a fan-out task: expand into children, run in parallel, aggregate.

        Flow:
        1. Expand fan-out task into children via service
        2. Execute children concurrently (up to max_concurrent)
        3. Each child: build prompt -> spawn agent -> auto_verify -> retry
        4. All children complete -> parent VERIFYING or COMPLETED
        5. Any child exhausts retries -> parent FAILED -> run pauses
        """
        from orchestrator.config.models import FanOutConfig

        fan_out: FanOutConfig = task_config.fan_out
        worktree_path = run.worktree_path
        if not worktree_path:
            raise AgentExecutionError(
                agent_runner_type.value, "Cannot run fan-out without worktree_path"
            )

        parent_task = await service.start_fan_out_parent(run.id, parent_task.id)
        await self._attempt_store.store_attempt_prompt(
            run.id,
            parent_task.id,
            builder_prompt=(
                "Fan-out coordinator\n"
                f"Input glob: {fan_out.input_glob}\n"
                f"Output pattern: {fan_out.output_pattern}\n"
                f"Max concurrent: {fan_out.max_concurrent}\n"
                f"Max attempts per child: {fan_out.max_attempts}"
            ),
            session=session,
        )
        await self._append_task_log(
            run.id,
            parent_task.id,
            [f"Starting fan-out execution for glob '{fan_out.input_glob}'."],
        )

        # Check if children already exist from a previous expansion (e.g. after
        # outer verification failure → revision back to BUILDING).
        existing_children: list[TaskState] = []
        for step in run.steps:
            for task in step.tasks:
                if task.parent_task_id == parent_task.id:
                    existing_children.append(task)

        if existing_children:
            # Re-run existing children instead of expanding again.
            # Reset only non-completed children to PENDING so already-finished
            # work is preserved (e.g. when resuming after a pause).
            logger.info(
                f"Run {run.id}: fan-out task {parent_task.id} has "
                f"{len(existing_children)} existing children, resetting for re-run"
            )

            # Get verifier feedback from the parent's most recent attempt
            verifier_feedback: str | None = None
            if parent_task.attempts:
                latest_attempt = parent_task.attempts[-1]
                verifier_feedback = getattr(latest_attempt, "verifier_comment", None)

            # Reset non-completed children to PENDING; completed ones are preserved
            await service.reset_fan_out_children(run.id, parent_task.id)

            children = existing_children
            # Separate already-completed children from those that need re-running
            completed_statuses = {TaskStatus.COMPLETED}
            already_done = [c for c in children if c.status in completed_statuses]
            children_to_run = [c for c in children if c.status not in completed_statuses]
            await self._append_task_log(
                run.id,
                parent_task.id,
                [
                    f"Reusing {len(children)} persisted fan-out children: "
                    f"{len(already_done)} already completed, "
                    f"{len(children_to_run)} to re-run."
                ],
            )
        else:
            # 1. Expand: create child tasks (first time)
            try:
                children = await service.expand_fan_out_task(run.id, parent_task.id)
            except StaleDataError:
                # Another concurrent caller already expanded this fan-out task.
                # Discard this expansion attempt and reload existing children.
                logger.warning(
                    f"Run {run.id}: StaleDataError expanding fan-out task {parent_task.id} "
                    "— another caller already expanded; reloading existing children."
                )
                if session is not None:
                    await session.rollback()
                run = await service.get_run(run.id)
                children = [
                    task
                    for step in run.steps
                    for task in step.tasks
                    if task.parent_task_id == parent_task.id
                ]
            verifier_feedback = None
            children_to_run = [c for c in children if c.status not in {TaskStatus.COMPLETED}]
            already_done = [c for c in children if c.status in {TaskStatus.COMPLETED}]
            await self._append_task_log(
                run.id,
                parent_task.id,
                [f"Expanded fan-out into {len(children)} persisted child tasks."],
            )

        if not children_to_run and not already_done:
            # No files matched. If the parent has an outer verifier, still run
            # it so the aggregate requirements can be graded instead of being
            # silently ignored.
            has_outer_verifier = bool(task_config.verifier.rubric)
            logger.warning(
                f"Run {run.id}: fan-out task {parent_task.id} produced 0 children, "
                f"marking as {'VERIFYING' if has_outer_verifier else 'COMPLETED'}"
            )
            await self._append_task_log(
                run.id,
                parent_task.id,
                [
                    "No fan-out inputs matched; "
                    + (
                        "moving parent to VERIFYING."
                        if has_outer_verifier
                        else "completing parent."
                    )
                ],
            )
            async with self._session_factory() as sess:
                svc = await self._create_service(sess)
                await svc.complete_fan_out_parent(
                    run.id,
                    parent_task.id,
                    all_passed=True,
                    to_verifying=has_outer_verifier,
                )
                await sess.commit()
            return

        # 2. Execute children with semaphore
        sem = asyncio.Semaphore(fan_out.max_concurrent)
        child_results: dict[str, bool] = {}  # child_id -> passed

        async def run_child(child: TaskState) -> None:
            """Execute a single child task with retries."""
            child_id = child.id
            passed = False

            for attempt_num in range(1, fan_out.max_attempts + 1):
                try:
                    # On the first attempt of a re-run (after outer verification
                    # failure), prepend the outer verifier's feedback so the
                    # agent knows what to fix.
                    child_feedback = verifier_feedback if attempt_num == 1 else None
                    async with sem:
                        passed = await self._execute_fan_out_child(
                            run=run,
                            child=child,
                            fan_out=fan_out,
                            task_config=task_config,
                            agent_runner_type=agent_runner_type,
                            agent_runner_config=agent_runner_config,
                            worktree_path=worktree_path,
                            step_context=step_context,
                            step_id=step_id,
                            available_tools=available_tools,
                            mcp_servers=mcp_servers,
                            attempt_num=attempt_num,
                            verifier_feedback=child_feedback,
                        )

                    if passed:
                        await self._append_task_log(
                            run.id,
                            parent_task.id,
                            [
                                f"Child {child.fan_out_index}: passed on attempt {attempt_num} "
                                f"for {child.fan_out_input}."
                            ],
                        )
                        break

                    # Auto-verify failed — retry if attempts remain
                    if attempt_num < fan_out.max_attempts:
                        logger.info(
                            f"Run {run.id}: child {child_id} attempt "
                            f"{attempt_num}/{fan_out.max_attempts} failed, retrying"
                        )
                    else:
                        logger.warning(
                            f"Run {run.id}: child {child_id} exhausted "
                            f"{fan_out.max_attempts} attempts"
                        )
                        await self._append_task_log(
                            run.id,
                            parent_task.id,
                            [
                                f"Child {child.fan_out_index}: exhausted {fan_out.max_attempts} "
                                f"attempts for {child.fan_out_input}."
                            ],
                        )
                except AgentRateLimitError as e:
                    # Rate limit hit — do NOT consume a retry slot.
                    # Propagate immediately so the gather aborts and the
                    # run is paused with reason="rate_limit".
                    logger.warning(
                        f"Run {run.id}: child {child_id} hit rate limit "
                        f"(resets at {e.resets_at}), aborting fan-out"
                    )
                    await self._append_task_log(
                        run.id,
                        parent_task.id,
                        [
                            f"Child {child.fan_out_index}: hit rate limit"
                            f"{f' (resets at {e.resets_at})' if e.resets_at else ''}"
                            f" on attempt {attempt_num}. Run will be paused."
                        ],
                    )
                    raise
                except InvalidTransitionError as e:
                    if e.from_status == RunStatus.PAUSED.value:
                        # Run was paused mid-fan-out (e.g. agent killed, server
                        # shutdown).  Don't burn retries — propagate so the
                        # gather stops and the parent stays in FAN_OUT_RUNNING
                        # for clean resumption later.
                        logger.info(
                            f"Run {run.id}: child {child_id} paused, "
                            f"stopping fan-out for later resumption"
                        )
                        raise
                    # Other transition errors are genuine failures
                    logger.error(f"Run {run.id}: child {child_id} attempt {attempt_num} error: {e}")
                    await self._append_task_log(
                        run.id,
                        parent_task.id,
                        [
                            f"Child {child.fan_out_index}: attempt {attempt_num} raised "
                            f"{type(e).__name__}: {e}"
                        ],
                    )
                    if attempt_num >= fan_out.max_attempts:
                        break
                except Exception as e:
                    logger.error(f"Run {run.id}: child {child_id} attempt {attempt_num} error: {e}")
                    await self._append_task_log(
                        run.id,
                        parent_task.id,
                        [
                            f"Child {child.fan_out_index}: attempt {attempt_num} raised "
                            f"{type(e).__name__}: {e}"
                        ],
                    )
                    if attempt_num >= fan_out.max_attempts:
                        break

            # After all retries, transition child to appropriate terminal status
            if not passed:
                async with self._session_factory() as sess:
                    svc = await self._create_service(sess)
                    await svc.update_child_task_state(
                        run.id,
                        child_id,
                        {"status": TaskStatus.FAILED},
                        parent_task_id=child.parent_task_id,
                        fan_out_index=child.fan_out_index or 0,
                    )

            child_results[child_id] = passed

        # Pre-populate results for already-completed children
        for c in already_done:
            child_results[c.id] = True

        if not children_to_run:
            # All children were already completed (e.g. pause after all finished
            # but before parent transitioned).  Skip straight to outcome.
            logger.info(
                f"Run {run.id}: all {len(already_done)} fan-out children "
                f"already completed, proceeding to parent outcome"
            )
            gather_results = []
        else:
            # Run remaining children concurrently.  If any child raises
            # InvalidTransitionError (run paused), it propagates out of the
            # gather as part of the results list.
            gather_results = await asyncio.gather(
                *[run_child(c) for c in children_to_run], return_exceptions=True
            )

        # Check if any child was interrupted by a run pause or rate limit.
        # If so, leave the parent in FAN_OUT_RUNNING for resumption.
        for result in gather_results:
            if (
                isinstance(result, InvalidTransitionError)
                and result.from_status == RunStatus.PAUSED.value
            ):
                await self._append_task_log(
                    run.id,
                    parent_task.id,
                    [
                        "Fan-out interrupted: run was paused mid-execution. "
                        "Children that completed are preserved; remaining "
                        "children will resume when the run is resumed."
                    ],
                )
                logger.info(
                    f"Run {run.id}: fan-out task {parent_task.id} interrupted "
                    f"by run pause, leaving in FAN_OUT_RUNNING for resumption"
                )
                return

            if isinstance(result, AgentRateLimitError):
                # Re-raise so the caller (_run_loop) can pause the run
                # with reason="rate_limit".
                raise result

        # 3. Determine parent outcome
        all_passed = all(child_results.get(c.id, False) for c in children)
        any_failed = any(not child_results.get(c.id, True) for c in children)

        # 4. Transition parent
        async with self._session_factory() as sess:
            svc = await self._create_service(sess)

            if any_failed:
                # Mark parent FAILED, which will pause the run
                await svc.complete_fan_out_parent(run.id, parent_task.id, all_passed=False)
                await sess.commit()
                await self._append_task_log(
                    run.id,
                    parent_task.id,
                    ["One or more fan-out children failed; parent marked FAILED."],
                )
                logger.warning(
                    f"Run {run.id}: fan-out task {parent_task.id} FAILED "
                    f"(children failed: "
                    f"{[c.id for c in children if not child_results.get(c.id, True)]})"
                )
            elif all_passed:
                # Check if parent has outer verifier (rubric)
                has_outer_verifier = bool(task_config.verifier.rubric)
                if has_outer_verifier:
                    await svc.complete_fan_out_parent(
                        run.id, parent_task.id, all_passed=True, to_verifying=True
                    )
                    await sess.commit()
                    await self._append_task_log(
                        run.id,
                        parent_task.id,
                        ["All fan-out children passed; parent moved to VERIFYING."],
                    )
                    logger.info(
                        f"Run {run.id}: fan-out task {parent_task.id} children "
                        f"all passed, moving to VERIFYING for outer verification"
                    )
                else:
                    await svc.complete_fan_out_parent(run.id, parent_task.id, all_passed=True)
                    await sess.commit()
                    await self._append_task_log(
                        run.id,
                        parent_task.id,
                        ["All fan-out children passed; parent marked COMPLETED."],
                    )
                    logger.info(
                        f"Run {run.id}: fan-out task {parent_task.id} COMPLETED "
                        f"(all {len(children)} children passed)"
                    )

    async def _execute_fan_out_child(
        self,
        run: Run,
        child: TaskState,
        fan_out: Any,  # FanOutConfig
        task_config: Any,  # TaskConfig (parent)
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        worktree_path: str,
        step_context: str | None = None,
        step_id: str | None = None,
        available_tools: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        attempt_num: int = 1,
        verifier_feedback: str | None = None,
    ) -> bool:
        """Execute a single fan-out child task.

        Builds the prompt, spawns agent, runs auto_verify.
        Returns True if auto_verify passes, False otherwise.
        """
        from orchestrator.workflow import (
            LocalAutoVerifyRunner,
            UnsafeWorktreePathError,
            run_auto_verify,
            resolve_template,
            resolve_worktree_path,
        )

        child_id = child.id
        input_path = child.fan_out_input or ""
        output_path = child.fan_out_output or ""

        # Start the child task with a task-scoped DB update to avoid clobbering
        # sibling child rows during concurrent fan-out execution.
        async with self._session_factory() as sess:
            svc = await self._create_service(sess)
            await svc.start_fan_out_child_task(run.id, child_id)
            await sess.commit()

        # Read input file content
        try:
            input_full = resolve_worktree_path(worktree_path, input_path)
            item_content = input_full.read_text()
        except (UnsafeWorktreePathError, FileNotFoundError, OSError) as e:
            item_content = f"[Error reading {input_path}: {e}]"

        item_stem = Path(input_path).stem

        # Resolve shared_context entries (pass run config so {{feature}} etc. resolve)
        config_vars: dict[str, str] = {k: str(v) for k, v in run.config.items() if v is not None}
        shared_parts: list[str] = []
        for ctx_entry in fan_out.shared_context:
            resolved = resolve_template(
                ctx_entry, variables=config_vars, worktree_path=worktree_path
            )
            shared_parts.append(resolved)

        # Build per_item_prompt with variables
        variables: dict[str, str] = {
            "item_path": input_path,
            "item_content": item_content,
            "item_stem": item_stem,
            "output_path": output_path,
        }
        # Add run config variables
        for k, v in run.config.items():
            if v is not None and k not in variables:
                variables[k] = str(v)

        prompt_body = resolve_template(
            fan_out.per_item_prompt,
            variables=variables,
            worktree_path=worktree_path,
        )

        # Build full prompt
        prompt_parts: list[str] = []
        if verifier_feedback:
            prompt_parts.append(
                f"IMPORTANT - Previous verification feedback:\n{verifier_feedback}\n"
            )
        if shared_parts:
            prompt_parts.append("## Shared Context\n" + "\n".join(shared_parts))
        if step_context:
            prompt_parts.append(f"## Step Context\n{step_context}")
        prompt_parts.append(f"## Task\n{prompt_body}")
        prompt_parts.append(f"\nInput file: {input_path}\nOutput file: {output_path}")

        full_prompt = "\n\n".join(prompt_parts)
        expected_run_branch = f"orchestrator/run-{run.id}"

        # Create agent and execute (apply max_turns limit if configured)
        child_agent_runner_config = agent_runner_config
        if fan_out.max_turns is not None:
            child_agent_runner_config = {**agent_runner_config, "max_turns": fan_out.max_turns}
        agent = self._create_agent(
            agent_runner_type, child_agent_runner_config, run.id, phase="building"
        )
        context = ExecutionContext(
            run_id=run.id,
            task_id=child_id,
            working_dir=worktree_path,
            prompt=full_prompt,
            requirements=[],
            api_base_url=self._api_base_url,
            step_id=step_id,
            expected_git_branch=expected_run_branch,
            available_tools=available_tools,
            mcp_servers=mcp_servers,
            work_mode=task_config.work_mode,
        )

        # Run the agent
        try:
            await self._phase_handler.execute_phase(
                phase="building",
                run=run,
                task_state=child,
                service=None,  # Children don't use service callbacks
                agent=agent,
                context=context,
                req_desc_to_id={},
                agent_runner_type_value=agent_runner_type.value,
                session=None,
            )
        except Exception as e:
            logger.error(f"Run {run.id}: child {child_id} agent error: {e}")
            # Mark child as failed for this attempt
            async with self._session_factory() as sess:
                svc = await self._create_service(sess)
                await svc.update_child_task_state(
                    run.id,
                    child_id,
                    {
                        "error": str(e),
                        "outcome": "failed",
                        "completed_at": datetime.now(timezone.utc),
                    },
                )
            return False

        # Run auto_verify if configured
        if fan_out.auto_verify is not None and fan_out.auto_verify.items:
            auto_vars = {
                "item_path": input_path,
                "item_stem": item_stem,
                "output_path": output_path,
            }
            runner = LocalAutoVerifyRunner()
            cwd = Path(worktree_path)

            results = await run_auto_verify(fan_out.auto_verify, runner, cwd, variables=auto_vars)
            all_passed = all(r.passed for r in results)

            # Store auto_verify results on the child's attempt
            async with self._session_factory() as sess:
                svc = await self._create_service(sess)
                if all_passed:
                    await svc.update_child_task_state(
                        run.id,
                        child_id,
                        {
                            "auto_verify_results": [r.model_dump() for r in results],
                            "outcome": "passed",
                            "completed_at": datetime.now(timezone.utc),
                            "status": TaskStatus.COMPLETED,
                        },
                        parent_task_id=child.parent_task_id,
                        fan_out_index=child.fan_out_index or 0,
                        fan_out_output=child.fan_out_output,
                    )
                else:
                    await svc.update_child_task_state(
                        run.id,
                        child_id,
                        {
                            "auto_verify_results": [r.model_dump() for r in results],
                            "outcome": "failed",
                            "completed_at": datetime.now(timezone.utc),
                        },
                    )

            return all_passed
        else:
            # No auto_verify: mark child as completed
            async with self._session_factory() as sess:
                svc = await self._create_service(sess)
                await svc.update_child_task_state(
                    run.id,
                    child_id,
                    {
                        "outcome": "passed",
                        "completed_at": datetime.now(timezone.utc),
                        "status": TaskStatus.COMPLETED,
                    },
                    parent_task_id=child.parent_task_id,
                    fan_out_index=child.fan_out_index or 0,
                    fan_out_output=child.fan_out_output,
                )

            return True

    async def _handle_verification(
        self,
        run: Run,
        task_state: TaskState,
        task_config: Any,  # TaskConfig from config/models.py
        service: WorkflowService,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        step_id: str | None = None,
        step_context: str | None = None,
        run_config: dict[str, Any] | None = None,
        available_tools: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
    ) -> None:
        """Handle the VERIFYING phase for a task.

        For tasks with no rubric (auto-verify only), automatically complete
        the verification. For tasks with a rubric, run the verifier agent.
        """
        from orchestrator.workflow import generate_verifier_prompt

        # Check if task has a rubric that needs LLM evaluation
        has_rubric = bool(task_config.verifier.rubric)

        if not has_rubric:
            # No rubric - auto-complete verification (auto-verify already ran)
            logger.info(f"Task {task_state.id}: no rubric, auto-completing verification")
            await service.complete_verification(run.id, task_state.id)
            return

        # Has rubric - need to run verifier agent
        logger.info(f"Task {task_state.id}: running verifier agent for rubric evaluation")
        phase = self._phase_for_task_status(task_state.status)

        # Use pinned verifier model from run state (snapshotted at creation time).
        # If the task carries a profile, agent_runner_config already reflects the
        # profile-resolved model; the run-level verifier_model must not override it.
        effective_verifier_config = resolve_verifier_config(
            agent_runner_config,
            run.verifier_model,
            task_has_profile=task_config.profile is not None,
        )

        # Create the agent for verification (pass run_id for death detection)
        agent = self._create_agent(
            agent_runner_type, effective_verifier_config, run.id, phase=phase
        )

        # Build the verifier context - worktree_path is required
        if not run.worktree_path:
            raise AgentExecutionError(
                agent_runner_type=agent_runner_type.value,
                message="Cannot run agent without worktree_path set on run",
            )
        working_dir = run.worktree_path
        # The verifier gets the same resolved contract as the builder, while
        # retaining no builder transcript or prior-attempt feedback.
        prompt = generate_verifier_prompt(
            task_config,
            task_state,
            step_context=step_context,
            run_config=run_config if run_config is not None else dict(run.config),
            model=effective_verifier_config.get("model"),
        )
        # Include both ID and description so agent can use the ID for callbacks
        requirements = [f"{item.req_id}: {item.desc}" for item in task_state.checklist]
        # Also build a map from description to ID for fuzzy matching
        req_desc_to_id = {item.desc.lower().strip(): item.req_id for item in task_state.checklist}

        expected_run_branch = f"orchestrator/run-{run.id}"

        # Pass end_commit for metadata — the worktree is already at this
        # commit because submit_for_verification captures HEAD after
        # auto-committing any leftover changes.
        end_commit = None
        if task_state.attempts:
            end_commit = task_state.attempts[-1].end_commit

        context = ExecutionContext(
            run_id=run.id,
            task_id=task_state.id,
            working_dir=working_dir,
            prompt=f"{prompt.system}\n\n{prompt.user}",
            requirements=requirements,
            api_base_url=self._api_base_url,
            end_commit=end_commit,
            step_id=step_id,
            expected_git_branch=expected_run_branch,
            available_tools=available_tools,
            mcp_servers=mcp_servers,
        )

        await self._phase_handler.execute_phase(
            phase="verifying",
            run=run,
            task_state=task_state,
            service=service,
            agent=agent,
            context=context,
            req_desc_to_id=req_desc_to_id,
            agent_runner_type_value=agent_runner_type.value,
        )

    async def _handle_recovery(
        self,
        run: Run,
        task_state: TaskState,
        service: WorkflowService,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        step_id: str | None = None,
        available_tools: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
    ) -> None:
        """Handle the RECOVERING phase for a task.

        Uses the stored recovery prompt from the latest attempt's builder_prompt
        field (set by trigger_recovery) and spawns an agent to diagnose the failure.
        The recovery agent calls MCP tools (complete_recovery, request_clarification)
        to drive resolution.
        """
        # The recovery prompt is stored in the latest attempt's builder_prompt
        recovery_prompt: str | None = None
        if task_state.attempts:
            recovery_prompt = task_state.attempts[-1].builder_prompt

        if not recovery_prompt:
            raise AgentExecutionError(
                agent_runner_type.value,
                "No recovery prompt found on latest attempt for RECOVERING task",
            )

        expected_run_branch = f"orchestrator/run-{run.id}"

        # Recovery has its own capability scope: only tools with live durable
        # callbacks may be advertised to the runner.
        agent = self._create_agent(
            agent_runner_type,
            agent_runner_config,
            run.id,
            phase="recovering",
        )

        # Build the context - worktree_path is required for agent execution
        if not run.worktree_path:
            raise AgentExecutionError(
                agent_runner_type=agent_runner_type.value,
                message="Cannot run agent without worktree_path set on run",
            )

        context = ExecutionContext(
            run_id=run.id,
            task_id=task_state.id,
            working_dir=run.worktree_path,
            prompt=recovery_prompt,
            requirements=[],
            api_base_url=self._api_base_url,
            step_id=step_id,
            expected_git_branch=expected_run_branch,
            available_tools=available_tools,
            mcp_servers=mcp_servers,
        )

        await self._phase_handler.execute_phase(
            phase="recovering",
            run=run,
            task_state=task_state,
            service=service,
            agent=agent,
            context=context,
            req_desc_to_id={},
            agent_runner_type_value=agent_runner_type.value,
        )

    @staticmethod
    def _phase_for_task_status(task_status: TaskStatus) -> str:
        """Map workflow task status to MCP phase."""
        if task_status == TaskStatus.VERIFYING:
            return "verifying"
        return "building"

    @staticmethod
    def _prepare_codex_config(
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        """Delegate to the codex config module for session recovery."""
        from orchestrator.runners.agents.codex.config import prepare_codex_config

        return prepare_codex_config(agent_runner_type, agent_runner_config)

    def _get_nudger_config(self) -> Any:
        """Extract nudger config from global config, if available."""
        if self._global_config and self._global_config.nudger:
            return self._global_config.nudger.to_agent_runner_config()
        return None

    def _create_agent(
        self,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        run_id: str | None = None,
        phase: str = "building",
    ) -> AgentRunner:
        """Create the appropriate agent via the registry-based factory."""
        from orchestrator.runners import agent_factory

        return agent_factory.create(
            agent_runner_type,
            agent_runner_config,
            run_id=run_id,
            phase=phase,
            nudger_config=self._get_nudger_config(),
            runner_monitor=self._runner_monitor,
            global_config=self._global_config,
        )

    def spawn_for_run(
        self,
        run_id: str,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
    ) -> bool:
        """Spawn an agent for a run in the background.

        Args:
            run_id: The run ID
            agent_runner_type: The type of agent to spawn
            agent_runner_config: Configuration for the agent

        Returns:
            True if an agent was spawned, False if spawning is disabled or
            the agent runner type is not managed.
        """
        if not self._spawn_agents:
            logger.info(f"Run {run_id}: agent spawning disabled, skipping")
            return False

        if agent_runner_type not in (
            AgentRunnerType.CLI_SUBPROCESS,
            AgentRunnerType.OPENHANDS_LOCAL,
            AgentRunnerType.OPENHANDS_DOCKER,
            AgentRunnerType.CODEX_SERVER,
        ):
            return False

        # Clear stale PID so the health monitor treats the agent as "not yet
        # spawned" until the new subprocess registers its PID via the
        # on_agent_metadata callback.  Without this, resuming a run whose old
        # process has died causes the monitor to immediately re-pause it.
        clean_config = {k: v for k, v in agent_runner_config.items() if k != "pid"}
        if "pid" in agent_runner_config:
            asyncio.create_task(self._attempt_store.persist_agent_metadata(run_id, {"pid": None}))

        task = asyncio.create_task(self._run_agent_loop(run_id, agent_runner_type, clean_config))
        task.add_done_callback(lambda t: self._on_agent_loop_done(run_id, t))
        self._running_tasks[run_id] = task
        logger.info(f"Run {run_id}: spawned {agent_runner_type.value} agent in background")
        return True

    def _on_agent_loop_done(self, run_id: str, task: asyncio.Task[None]) -> None:
        """Callback when an executor task finishes.

        If the task raised an exception that wasn't caught by _run_agent_loop's
        own handlers (shouldn't happen, but defense-in-depth), schedule a
        pause so the run doesn't stay stuck as ACTIVE forever.
        """
        exc = task.exception() if not task.cancelled() else None
        if exc is not None:
            logger.error(f"Run {run_id}: executor task died with unhandled exception: {exc}")
            asyncio.ensure_future(self._emergency_pause(run_id, str(exc)))

    async def _emergency_pause(self, run_id: str, error_msg: str) -> None:
        """Last-resort pause for runs whose executor task crashed."""
        try:
            async with self._session_factory() as session:
                service = await self._create_service(session)
                run = await service.get_run(run_id)
                if run.status == RunStatus.ACTIVE:
                    await service.apply_pause_run(run_id, reason="executor_crash")
                    await session.commit()
                    logger.info(f"Run {run_id}: emergency-paused after executor crash")
        except Exception:
            logger.exception(f"Run {run_id}: failed to emergency-pause")

    async def cancel_run(self, run_id: str) -> None:
        """Cancel a running agent for a run."""
        task = self._running_tasks.get(run_id)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self._running_tasks.pop(run_id, None)
            logger.info(f"Run {run_id}: agent cancelled")

    def heartbeat(self, run_id: str) -> None:
        """Record that the executor loop for *run_id* is alive right now.

        Called each iteration of the agent loop — even during PID-less phases
        like auto-verify, fan-out coordination, or test execution — so the
        stale-run sweeper knows the executor is still making progress.
        """
        self._heartbeats[run_id] = datetime.now(timezone.utc)

    def last_heartbeat(self, run_id: str) -> datetime | None:
        """Return the last heartbeat timestamp, or None if never recorded."""
        return self._heartbeats.get(run_id)

    def is_running(self, run_id: str) -> bool:
        """Check if an executor is actively running for a run.

        Returns True if the asyncio task exists in _running_tasks, OR if a
        recent heartbeat was recorded (within heartbeat_stale_seconds).  This
        prevents false negatives during PID-less phases where the executor
        loop is alive but no subprocess is active.
        """
        if run_id in self._running_tasks:
            return True
        # Fallback: check heartbeat for recently-alive executors
        last_hb = self._heartbeats.get(run_id)
        if last_hb is not None:
            age = (datetime.now(timezone.utc) - last_hb).total_seconds()
            if age < self.heartbeat_stale_seconds:
                return True
        return False
