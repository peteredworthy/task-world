"""Prepare a graph run's worktree before an accepted start or resume."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import GlobalConfig, RoutineSource, discover_routines
from orchestrator.git import (
    SeedStaleness,
    WorktreeManager,
    classify_seed_staleness,
    coordination_file_exists,
    get_worktree_preparation_lock_path,
    resolve_branch_sha,
)
from orchestrator.runners import copy_routine_files_git, copy_routine_files_local
from orchestrator.graph_runtime.evaluation_authority import (
    EVALUATION_AUTHORIZATION_KEY,
    EvaluationAdmissionError,
    record_bound_evaluation_preparation,
    validate_bound_evaluation_run,
    validate_bound_evaluation_worktree,
)

if TYPE_CHECKING:
    from orchestrator.state import Run
    from orchestrator.workflow import WorkflowService, WorktreeMutationCoordinator

logger = logging.getLogger(__name__)
T = TypeVar("T")


async def _joined_worktree_io(operation: Callable[[], T]) -> T:
    """Join a cancelled Git/file operation before another owner sees the tree."""
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            task.exception()
        raise


class SeedAction(str, Enum):
    PROCEED = "proceed"
    PROCEED_WARN = "proceed_warn"
    REFUSE = "refuse"


def decide_seed_action(staleness: SeedStaleness, *, allow_stale_base: bool) -> SeedAction:
    """Refuse only a stale base the operator did not explicitly permit."""
    if staleness == SeedStaleness.MATCH:
        return SeedAction.PROCEED
    if staleness == SeedStaleness.STALE and not allow_stale_base:
        return SeedAction.REFUSE
    return SeedAction.PROCEED_WARN


class GraphWorktreePreparer:
    """Graph start/resume worktree side effects with durable service receipts."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        service_factory: Callable[[AsyncSession], Awaitable[WorkflowService]],
        global_config: GlobalConfig,
        *,
        allow_missing_repository: bool = False,
        utcnow: Callable[[], datetime] | None = None,
        worktree_mutations: WorktreeMutationCoordinator | None = None,
        worktree_manager_factory: type[WorktreeManager] = WorktreeManager,
    ) -> None:
        from orchestrator.workflow import WorktreeMutationCoordinator

        self._session_factory = session_factory
        self._service_factory = service_factory
        self._global_config = global_config
        self._allow_missing_repository = allow_missing_repository
        self._utcnow = utcnow or (lambda: datetime.now(UTC))
        self._worktree_mutations = worktree_mutations or WorktreeMutationCoordinator()
        self._worktree_manager_factory = worktree_manager_factory

    async def prepare(self, run_id: str, payload: dict[str, object] | None = None) -> bool:
        """Create or read back the run worktree before graph activation."""
        from orchestrator.graph_runtime.semantic_workspace_ownership import (
            require_semantic_workspaces_settled,
        )

        await require_semantic_workspaces_settled(self._session_factory, run_id, now=self._utcnow)
        if payload is not None and payload.get("resume_strategy") == "reset_worktree":
            return False
        # Keep non-mutating and refused paths unchanged: they do not need a
        # checkout lock or a worktree directory. The owned path re-reads the
        # run in a fresh session after acquiring its process-external lock.
        async with self._session_factory() as session:
            service = await self._service_factory(session)
            run = await service.get_run(run_id)
            if not await self._validate_evaluation_preparation(session, service, run_id):
                return False
            if not run.worktree_enabled or not run.source_branch:
                return True
            existing = (
                Path(run.worktree_path)
                if run.worktree_path
                and await asyncio.to_thread((Path(run.worktree_path) / ".git").exists)
                else None
            )
            repo_path = self._global_config.paths.get_repos_path() / run.repo_name
            if existing is None and not await asyncio.to_thread(repo_path.is_dir):
                if self._allow_missing_repository:
                    return True
                await service.request_worktree_creation(run_id, run.repo_name, run.source_branch)
                await service.fail_worktree_creation(
                    run_id, f"repo {run.repo_name} not found at {repo_path}"
                )
                return False
            lock_file = await asyncio.to_thread(
                get_worktree_preparation_lock_path, existing or repo_path, run_id
            )
            if existing is not None:
                try:
                    has_lock = lock_file is not None and await asyncio.to_thread(
                        coordination_file_exists, lock_file
                    )
                except OSError as exc:
                    await service.fail_worktree_creation(run_id, str(exc))
                    return False
                if not has_lock:
                    return await self._validate_evaluation_preparation(
                        session, service, run_id, existing
                    )
        # Separate service instances and processes must not reuse a checkout
        # between physical creation and the durable preparation receipt.
        digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        owner = self._global_config.paths.get_worktrees_path() / f".prepare-{digest}"
        return await self._worktree_mutations.run(
            owner, lambda: self._prepare_owned(run_id), lock_file=lock_file
        )

    async def _prepare_owned(self, run_id: str) -> bool:
        """Prepare and persist a checkout while holding exact-run ownership."""
        async with self._session_factory() as session:
            service = await self._service_factory(session)
            run = await service.get_run(run_id)
            if not await self._validate_evaluation_preparation(session, service, run_id):
                return False
            if not run.worktree_enabled or not run.source_branch:
                return True
            source_branch = run.source_branch
            if run.worktree_path and (Path(run.worktree_path) / ".git").exists():
                path = Path(run.worktree_path)
                valid = await self._validate_evaluation_preparation(session, service, run_id, path)
                if valid and EVALUATION_AUTHORIZATION_KEY in run.config:
                    repo_path = self._global_config.paths.get_repos_path() / run.repo_name
                    manager = self._worktree_manager_factory(
                        repo_path, self._global_config.paths.get_worktrees_path()
                    )
                    try:
                        await _joined_worktree_io(lambda: manager.complete_creation(run_id, path))
                    except Exception as exc:
                        await service.fail_worktree_creation(run_id, str(exc))
                        return False
                return valid

            repos_dir = self._global_config.paths.get_repos_path()
            worktrees_dir = self._global_config.paths.get_worktrees_path()
            repo_path = repos_dir / run.repo_name
            if not repo_path.is_dir():
                if self._allow_missing_repository:
                    return True
                await service.request_worktree_creation(run_id, run.repo_name, run.source_branch)
                await service.fail_worktree_creation(
                    run_id, f"repo {run.repo_name} not found at {repo_path}"
                )
                return False

            await service.request_worktree_creation(run_id, run.repo_name, run.source_branch)
            actual_seed_sha = await asyncio.to_thread(
                resolve_branch_sha, repo_path, run.source_branch
            )
            staleness = await asyncio.to_thread(
                classify_seed_staleness, repo_path, run.intended_seed_sha, actual_seed_sha
            )
            allow_stale_base = bool(run.config.get("allow_stale_base"))
            action = decide_seed_action(staleness, allow_stale_base=allow_stale_base)
            if action == SeedAction.REFUSE:
                reason = (
                    f"stale_seed_base: run {run_id} was created against "
                    f"{run.repo_name}/{run.source_branch}={run.intended_seed_sha}, "
                    f"but the repo's current head is {actual_seed_sha}, which is "
                    "BEHIND the intended seed SHA. Set config.allow_stale_base=true "
                    "to override."
                )
                await service.fail_worktree_creation(run_id, reason)
                return False
            if action == SeedAction.PROCEED_WARN:
                logger.warning(
                    "Run %s: seed staleness=%s intended=%s actual=%s",
                    run_id,
                    staleness.value,
                    run.intended_seed_sha,
                    actual_seed_sha,
                )
            try:
                manager = self._worktree_manager_factory(
                    repo_path,
                    worktrees_dir,
                    server_port=self._global_config.server.port,
                    worktree_base_port=self._global_config.server.worktree_base_port,
                )
                frozen_evaluation = EVALUATION_AUTHORIZATION_KEY in run.config
                info = await _joined_worktree_io(
                    lambda: manager.ensure_exists(
                        run.id,
                        source_branch,
                        run.worktree_path,
                        defer_completion=frozen_evaluation,
                    )
                )
                if frozen_evaluation and info.created:
                    # Only this fresh Git creation attests metadata origin. An
                    # orphan/reused checkout must retain its existing receipt.
                    await record_bound_evaluation_preparation(
                        session,
                        run_id=run_id,
                        worktree_path=info.path,
                        now=self._utcnow(),
                    )
                elif frozen_evaluation and not await self._validate_evaluation_preparation(
                    session, service, run_id, info.path
                ):
                    return False
                if not frozen_evaluation and not run.routine_source_dir:
                    run.routine_source_dir = await asyncio.to_thread(
                        self._resolve_routine_source_dir, run
                    )
                if not frozen_evaluation:
                    await _joined_worktree_io(
                        lambda: self._copy_routine_files(run, repo_path, info.path)
                    )
                run = await service.set_worktree_path(
                    run_id, str(info.path), source_branch_sha=info.commit
                )
                valid = await self._validate_evaluation_preparation(
                    session, service, run_id, info.path
                )
                if valid and frozen_evaluation and info.created:
                    await _joined_worktree_io(lambda: manager.complete_creation(run_id, info.path))
                return valid
            except Exception as exc:
                # A preparation receipt and path form one transaction. Do not
                # accidentally publish the receipt when recording a failure.
                await session.rollback()
                await service.fail_worktree_creation(run_id, str(exc))
                return False

    async def _validate_evaluation_preparation(
        self,
        session: AsyncSession,
        service: WorkflowService,
        run_id: str,
        worktree_path: Path | None = None,
    ) -> bool:
        """Refuse stale authority before seeding, including reused checkouts."""
        try:
            if worktree_path is None:
                await validate_bound_evaluation_run(session, run_id=run_id, now=self._utcnow())
            else:
                await validate_bound_evaluation_worktree(
                    session,
                    run_id=run_id,
                    worktree_path=worktree_path,
                    now=self._utcnow(),
                )
        except EvaluationAdmissionError as exc:
            await service.fail_worktree_creation(run_id, f"evaluation preparation refused: {exc}")
            return False
        return True

    def _resolve_routine_source_dir(self, run: Run) -> str | None:
        if not run.routine_id:
            return None
        paths = self._global_config.routines.dirs
        routines = discover_routines([(Path(path), RoutineSource.LOCAL) for path in paths])
        for routine in routines:
            if routine.config.id == run.routine_id and isinstance(routine.path, Path):
                return str(routine.path.parent)
        return None

    @staticmethod
    def _copy_routine_files(run: Run, repo_path: Path, worktree_path: Path) -> None:
        if (run.routine_embedded or {}).get("graph") is not None:
            # Programs are self-contained. Copying legacy scaffolding would alter
            # the source tree that read-only commands must attest.
            return
        try:
            if run.routine_source_dir:
                copy_routine_files_local(
                    source_dir=Path(run.routine_source_dir), worktree_path=worktree_path
                )
            elif run.routine_path and run.routine_commit:
                copy_routine_files_git(
                    repo_path=repo_path,
                    routine_path=run.routine_path,
                    routine_commit=run.routine_commit,
                    worktree_path=worktree_path,
                )
        except Exception:
            logger.exception("Run %s: optional routine file copy failed", run.id)
