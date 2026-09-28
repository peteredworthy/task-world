"""Prepare a graph run's worktree before an accepted start or resume."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import GlobalConfig, RoutineSource, discover_routines
from orchestrator.git import (
    SeedStaleness,
    WorktreeManager,
    classify_seed_staleness,
    resolve_branch_sha,
)
from orchestrator.runners import copy_routine_files_git, copy_routine_files_local

if TYPE_CHECKING:
    from orchestrator.state import Run
    from orchestrator.workflow import WorkflowService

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
    ) -> None:
        self._session_factory = session_factory
        self._service_factory = service_factory
        self._global_config = global_config
        self._allow_missing_repository = allow_missing_repository

    async def prepare(self, run_id: str, payload: dict[str, object] | None = None) -> bool:
        """Create or read back the run worktree before graph activation."""
        if payload is not None and payload.get("resume_strategy") == "reset_worktree":
            return False
        async with self._session_factory() as session:
            service = await self._service_factory(session)
            run = await service.get_run(run_id)
            if not run.worktree_enabled or not run.source_branch:
                return True
            source_branch = run.source_branch
            if run.worktree_path and (Path(run.worktree_path) / ".git").exists():
                return True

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
                manager = WorktreeManager(
                    repo_path,
                    worktrees_dir,
                    server_port=self._global_config.server.port,
                    worktree_base_port=self._global_config.server.worktree_base_port,
                )
                info = await _joined_worktree_io(
                    lambda: manager.ensure_exists(run.id, source_branch, run.worktree_path)
                )
                run = await service.set_worktree_path(
                    run_id, str(info.path), source_branch_sha=info.commit
                )
                if not run.routine_source_dir:
                    run.routine_source_dir = await asyncio.to_thread(
                        self._resolve_routine_source_dir, run
                    )
                await _joined_worktree_io(
                    lambda: self._copy_routine_files(run, repo_path, info.path)
                )
                return True
            except Exception as exc:
                await service.fail_worktree_creation(run_id, str(exc))
                return False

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
