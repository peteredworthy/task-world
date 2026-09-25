"""Agent liveness monitoring and death handling."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from orchestrator.config.enums import AgentRunnerType, RunStatus, TaskStatus
from orchestrator.config.global_config import GlobalConfig
from orchestrator.state.models import Run
from orchestrator.workflow import AgentDiedEvent, RunStatusChanged

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from orchestrator.db import RunLivenessRecord
    from orchestrator.workflow import WorkflowEvent
    from orchestrator.workflow.locks import LockManager

logger = logging.getLogger(__name__)


async def _is_container_running(container_id: str) -> bool:
    """Check if a Docker container is running.

    Uses 'docker inspect' to check container state.
    Returns True only if the container exists and is in 'running' state.
    """
    try:
        # Run docker inspect and parse the JSON output
        # The --format flag extracts just the State.Running field
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "inspect",
            "--format={{.State.Running}}",
            container_id,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()

        if proc.returncode != 0:
            return False

        # Docker returns "true" or "false" as a string
        return stdout.decode().strip() == "true"
    except Exception as e:
        logger.warning(f"Failed to check container {container_id}: {e}")
        return False


class AgentRunnerMonitor:
    """Watches agent processes and transitions runs on unexpected death.

    Provides methods to:
    - Handle notification of agent death (on_agent_died)
    - Check if a run's agent is still alive (check_agent_alive)
    - Recover runs on startup (used by startup recovery logic)

    This class requires database services to persist state changes and log events.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        global_config: GlobalConfig | None = None,
        lock_manager: LockManager | None = None,
    ) -> None:
        """Initialize the agent monitor.

        Args:
            session_factory: Async session factory for creating fresh DB sessions.
                Required for on_agent_died and recover_active_runs_on_startup.
                Optional when only check_agent_alive is needed.
            global_config: Global configuration (used for timeouts, etc).
            lock_manager: Optional lock manager. When provided, on_agent_died
                releases any task locks held by the dead agent to prevent
                orphaned locks that could block future task execution.
        """
        self._session_factory = session_factory
        self._global_config = global_config or GlobalConfig()
        self._lock_manager = lock_manager

    async def on_agent_died(
        self,
        run_id: str,
        agent_runner_type: AgentRunnerType,
        exit_code: int | None = None,
        reason: str = "agent_process_died",
        pause_run: bool = True,
        task_id: str | None = None,
    ) -> None:
        """Handle unexpected agent death.

        This is called by agent wrappers when they detect the agent process
        has died unexpectedly (not via normal completion or orchestrator kill).

        When pause_run=True (default), the run is transitioned from ACTIVE to
        PAUSED so the user can resume with the same or a different agent.  When
        pause_run=False the death event is logged but the run state is left
        untouched — use this when the caller (e.g. the executor loop) will
        handle the pause itself via the normal error-handling path.

        Creates a fresh DB session to avoid stale-session issues.

        Args:
            run_id: The run whose agent died.
            agent_runner_type: The type of agent that died.
            exit_code: Optional exit code if available.
            reason: Reason string (e.g., "agent_process_died", "agent_not_running_on_startup").
            pause_run: Whether to transition the run to PAUSED (default True).
                Set to False when called from within the executor loop where
                the error will propagate to _run_loop's exception handler.
        """
        if self._session_factory is None:
            raise RuntimeError("AgentRunnerMonitor requires a session_factory to use on_agent_died")

        from orchestrator.db import (
            RunRepository,
            commit_with_event_outbox,
            create_wired_event_store_v2,
        )
        from orchestrator.workflow import UpdateRunStatusCommand, handle_update_run_status

        async with self._session_factory() as session:
            repo = RunRepository(session)
            event_store = create_wired_event_store_v2(session)

            run = await repo.get(run_id)

            if run.execution_mode == "graph":
                logger.info(
                    "Run %s: legacy agent monitor ignores graph-owned lifecycle",
                    run_id,
                )
                return

            # Only handle if the run is still ACTIVE
            # (might have been manually paused/stopped in the meantime)
            if run.status != RunStatus.ACTIVE:
                logger.info(f"Run {run_id}: agent died but run is {run.status}, no action taken")
                return

            # Release any task locks held by the dead agent.
            # When an agent dies mid-task, the lock it acquired on BUILDING or
            # VERIFYING tasks remains held in-memory. Releasing them here prevents
            # orphaned locks and ensures the next agent that picks up the run can
            # acquire locks without stale state blocking it.
            if self._lock_manager is not None:
                for step in run.steps:
                    for task in step.tasks:
                        if task.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING):
                            released = self._lock_manager.release(task.id, "default")
                            if released:
                                logger.debug(
                                    f"Run {run_id}: released orphaned lock on task "
                                    f"{task.id} (status={task.status.value}) after "
                                    f"agent {agent_runner_type.value} death"
                                )

            # Log the agent death event
            event = AgentDiedEvent(
                timestamp=datetime.now(timezone.utc),
                run_id=run_id,
                event_type="agent_died",
                agent_runner_type=agent_runner_type,
                exit_code=exit_code,
                reason=reason,
                task_id=task_id,
            )
            await event_store.append([event])

            if pause_run:
                old_status = run.status
                await handle_update_run_status(
                    UpdateRunStatusCommand(
                        run_id=run_id,
                        old_status=old_status,
                        new_status=RunStatus.PAUSED,
                        pause_reason=reason,
                    ),
                    event_store,
                    session,
                )

            await commit_with_event_outbox(session)

        if pause_run:
            logger.warning(
                f"Run {run_id}: agent {agent_runner_type.value} died (exit_code={exit_code}), "
                f"transitioned to PAUSED. Reason: {reason}"
            )
        else:
            logger.warning(
                f"Run {run_id}: agent {agent_runner_type.value} died (exit_code={exit_code}), "
                f"logged event only (pause_run=False). Reason: {reason}"
            )

    async def check_agent_alive(self, run: Run) -> bool:
        """Check if a run's agent is still active.

        Different checks are performed based on the agent runner type:
        - CLI_SUBPROCESS: Check if PID from agent_runner_config is alive
        - OPENHANDS_DOCKER: Check if container from agent_runner_config is running
        - OPENHANDS_LOCAL: Always returns False (in-process agent gone after restart)

        Args:
            run: The run to check.

        Returns:
            True if the agent is still alive/active, False otherwise.
        """
        if run.agent_runner_type is None:
            return False

        if run.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS:
            # CLIAgent spawns a NEW subprocess per task (each execute() call
            # creates a fresh `claude` process).  Between tasks the old PID is
            # dead while the executor loop is still running.  PID-based health
            # checking therefore causes false "agent died" events that pause
            # the run mid-flight.
            #
            # Like OPENHANDS_LOCAL / CODEX_SERVER, the executor's
            # own try/except handles subprocess failures, so the health monitor
            # should not interfere during normal operation.  On startup recovery,
            # recover_active_runs_on_startup handles orphaned runs separately.
            return True

        elif run.agent_runner_type == AgentRunnerType.OPENHANDS_DOCKER:
            # Check if container from run metadata is still running
            container_id = run.agent_runner_config.get("container_id")
            if container_id is None:
                return False
            return await _is_container_running(container_id)

        elif run.agent_runner_type == AgentRunnerType.OPENHANDS_LOCAL:
            # In-process agent — runs via asyncio.to_thread inside the
            # executor task.  The executor's own try/except handles failures,
            # so the health monitor should not interfere while it's running.
            # On startup recovery, recover_active_runs_on_startup handles
            # orphaned runs separately.
            return True

        elif run.agent_runner_type == AgentRunnerType.CODEX_SERVER:
            # CodexServerAgent spawns a NEW subprocess per task (each execute()
            # call creates a fresh codex app-server process).  Between tasks the
            # old PID is dead while the executor loop is still running.  PID-based
            # health checking therefore causes false "agent died" events that
            # pause the run mid-flight.
            #
            # Like OPENHANDS_LOCAL, the executor's own try/except
            # handles subprocess failures, so the health monitor should not
            # interfere during normal operation.  On startup recovery,
            # recover_active_runs_on_startup handles orphaned runs separately.
            return True

        # Unknown agent runner type
        return False

    async def recover_active_runs_on_startup(self) -> list[str]:
        """Check all ACTIVE runs and pause those whose agents are no longer alive.

        This is called on application startup to handle runs that were ACTIVE
        when the orchestrator was shut down.

        Creates a fresh DB session to list runs. Each on_agent_died call
        creates its own session internally.

        Returns:
            List of run IDs that were transitioned to PAUSED.
        """
        if self._session_factory is None:
            raise RuntimeError(
                "AgentRunnerMonitor requires a session_factory to use recover_active_runs_on_startup"
            )

        from orchestrator.db import (
            RunRepository,
            commit_with_event_outbox,
            create_wired_event_store_v2,
        )

        dead_runs: list[RunLivenessRecord] = []

        # Get all ACTIVE runs using a fresh session
        async with self._session_factory() as session:
            repo = RunRepository(session)
            active_runs = await repo.list_liveness_records_by_status(RunStatus.ACTIVE)

        # In-process agent runner types cannot survive a server restart, so they
        # are always considered dead on startup regardless of check_agent_alive
        # (which returns True for them during normal operation to avoid the
        # periodic health monitor killing them prematurely).
        _IN_PROCESS_AGENT_TYPES = {
            AgentRunnerType.OPENHANDS_LOCAL,
            AgentRunnerType.CODEX_SERVER,  # per-task subprocess; cannot survive restart
            AgentRunnerType.CLI_SUBPROCESS,  # per-task subprocess; cannot survive restart
        }

        for run in active_runs:
            if run.execution_mode == "graph":
                continue

            if run.agent_runner_type in _IN_PROCESS_AGENT_TYPES:
                agent_alive = False
            else:
                agent_alive = await self.check_agent_alive(
                    Run(
                        id=run.id,
                        repo_name=run.repo_name,
                        status=run.status,
                        agent_runner_type=run.agent_runner_type,
                        agent_runner_config=run.agent_runner_config,
                    )
                )

            if not agent_alive:
                dead_runs.append(run)
            else:
                logger.info(f"Run {run.id}: agent still alive, no action needed")

        if not dead_runs:
            return []

        timestamp = datetime.now(timezone.utc)
        events: list[WorkflowEvent] = []
        for run in dead_runs:
            agent_runner_type = run.agent_runner_type or AgentRunnerType.CLI_SUBPROCESS
            events.extend(
                [
                    AgentDiedEvent(
                        timestamp=timestamp,
                        run_id=run.id,
                        event_type="agent_died",
                        agent_runner_type=agent_runner_type,
                        exit_code=None,
                        reason="agent_not_running_on_startup",
                    ),
                    RunStatusChanged(
                        timestamp=timestamp,
                        run_id=run.id,
                        event_type="run_status_changed",
                        old_status=RunStatus.ACTIVE,
                        new_status=RunStatus.PAUSED,
                        pause_reason="agent_not_running_on_startup",
                    ),
                ]
            )

        async with self._session_factory() as session:
            event_store = create_wired_event_store_v2(session)
            await event_store.append(events)
            await commit_with_event_outbox(session)

        paused_runs = [run.id for run in dead_runs]
        logger.warning(
            "Startup recovery: %d active run(s) had no surviving agent; moved to PAUSED. "
            "Reason: agent_not_running_on_startup. Run IDs: %s",
            len(paused_runs),
            ", ".join(paused_runs),
        )
        return paused_runs
