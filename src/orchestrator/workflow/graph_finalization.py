"""Graph-owned worktree finalization with durable Git request and receipt events."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import cast

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import (
    EventV2Model,
    RunRepository,
    commit_with_event_outbox,
    create_wired_event_store_v2,
)
from orchestrator.git import (
    git_command,
    WorktreeCommitError,
    commit_uncommitted_changes_or_raise,
)
from orchestrator.graph_runtime import (
    ProcessQuiescenceError,
    graph_aggregate_id,
    require_semantic_workspaces_settled,
)
from orchestrator.workflow import (
    CompleteRunWorktreeCommitCommand,
    FailRunWorktreeCommitCommand,
    RequestRunWorktreeCommitCommand,
    GraphFinalizationBaselineAccepted,
    WorktreeMutationCoordinator,
    handle_complete_run_worktree_commit,
    handle_fail_run_worktree_commit,
    handle_request_run_worktree_commit,
)
from orchestrator.workflow.errors import RunFinalizationError


_COMMIT_TYPE = "graph_run_finalization"
_TASK_ID = "__run_finalization__"


class _BranchHead(BaseModel, frozen=True):
    ref: str
    commit: str
    tree: str
    parents: tuple[str, ...]
    subject: str


def _branch_head(path: Path) -> _BranchHead:
    """Read the committed object, independent of the mutable index and checkout."""

    def git(*args: str) -> str:
        return subprocess.run(
            git_command(path, *args),
            close_fds=False,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.rstrip("\n")

    ref = git("symbolic-ref", "--quiet", "HEAD")
    commit, tree, parents, subject = git(
        "--no-replace-objects", "log", "-1", "--format=%H%x00%T%x00%P%x00%s", ref, "--"
    ).split("\0", 3)
    return _BranchHead(
        ref=ref, commit=commit, tree=tree, parents=tuple(parents.split()), subject=subject
    )


class GraphRunFinalizer:
    """Ensure a graph's accepted tree has one durable finalization receipt."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        mutations: WorktreeMutationCoordinator | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._mutations = mutations or WorktreeMutationCoordinator()

    async def ensure_initial_baseline(self, run_id: str) -> None:
        """Accept the pre-execution worktree tree before graph events can run."""
        async with self._session_factory() as session:
            run = await RunRepository(session).get(run_id)
            worktree_path = run.worktree_path
        if not worktree_path:
            raise RunFinalizationError(run_id, "graph run has no worktree path")

        async def _owned() -> None:
            async with self._session_factory() as session:
                if await self._baseline_tree(session, run_id) is not None:
                    return
                position = await session.scalar(
                    select(func.max(EventV2Model.version)).where(
                        EventV2Model.aggregate_id == graph_aggregate_id(run_id)
                    )
                )
                if position is not None:
                    raise RunFinalizationError(
                        run_id, "cannot accept initial tree after graph execution began"
                    )
            path = Path(worktree_path)
            if not path.is_dir():
                raise RunFinalizationError(run_id, "graph worktree is missing")
            try:
                head = await asyncio.to_thread(_branch_head, path)
                accepted_tree = await asyncio.to_thread(_snapshot_worktree_tree, path)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise RunFinalizationError(
                    run_id, f"cannot snapshot graph worktree: {exc}"
                ) from exc
            if not head.commit or not accepted_tree:
                raise RunFinalizationError(run_id, "graph worktree has no committed baseline")
            async with self._session_factory() as session:
                if await self._baseline_tree(session, run_id) is not None:
                    return
                position = await session.scalar(
                    select(func.max(EventV2Model.version)).where(
                        EventV2Model.aggregate_id == graph_aggregate_id(run_id)
                    )
                )
                if position is not None:
                    raise RunFinalizationError(
                        run_id, "graph execution began before baseline acceptance"
                    )
                await create_wired_event_store_v2(session).append(
                    GraphFinalizationBaselineAccepted(
                        run_id=run_id,
                        worktree_path=worktree_path,
                        accepted_tree_sha=accepted_tree,
                        head_commit=head.commit,
                        branch_ref=head.ref,
                    )
                )
                await commit_with_event_outbox(session)

        await self._mutations.run(worktree_path, _owned)

    async def ensure_receipt(self, run_id: str) -> None:
        try:
            await require_semantic_workspaces_settled(self._session_factory, run_id)
        except ProcessQuiescenceError as exc:
            raise RunFinalizationError(run_id, str(exc)) from exc
        async with self._session_factory() as session:
            run = await RunRepository(session).get(run_id)
            worktree_path = run.worktree_path
        if not worktree_path:
            reason = "graph run has no worktree path"
            await self._record_failure(run_id, "", reason)
            raise RunFinalizationError(run_id, reason)

        async def _owned() -> None:
            await self._ensure_owned(run_id, Path(worktree_path))

        await self._mutations.run(worktree_path, _owned)

    async def _ensure_owned(self, run_id: str, path: Path) -> None:
        async with self._session_factory() as session:
            accepted_tree = await self._accepted_tree(session, run_id)
            request = await self._latest_request(session, run_id)
            branch_ref = await self._expected_branch(session, run_id)

        if accepted_tree is None:
            reason = "completed graph has no durable accepted tree"
            await self._record_failure(run_id, str(path), reason)
            raise RunFinalizationError(run_id, reason)
        async with self._session_factory() as session:
            has_receipt = await self._has_receipt(session, run_id, accepted_tree)
        if not path.is_dir():
            reason = "graph worktree is missing"
            await self._record_failure(run_id, str(path), reason)
            raise RunFinalizationError(run_id, reason)
        try:
            head = await self._verify_branch(run_id, path, branch_ref)
            if has_receipt:
                if head.tree != accepted_tree:
                    raise RunFinalizationError(
                        run_id, "finalized branch tree differs from accepted graph content"
                    )
                return
        except RunFinalizationError as exc:
            await self._record_failure(run_id, str(path), str(exc))
            raise
        head_before = head.commit
        request_head_before: str | None = None
        if request is None:
            async with self._session_factory() as session:
                await handle_request_run_worktree_commit(
                    RequestRunWorktreeCommitCommand(
                        run_id=run_id,
                        task_id=_TASK_ID,
                        worktree_path=str(path),
                        commit_type=_COMMIT_TYPE,
                        message=f"Finalize graph run {run_id}",
                        reason="graph_run_completion",
                        head_before=head_before,
                    ),
                    create_wired_event_store_v2(session),
                    session,
                )
                await commit_with_event_outbox(session)
        else:
            raw_head_before = request.get("head_before")
            if raw_head_before is not None and not isinstance(raw_head_before, str):
                reason = "invalid finalization request head"
                await self._record_failure(run_id, str(path), reason)
                raise RunFinalizationError(run_id, reason)
            request_head_before = raw_head_before
        if request is not None and head_before != request_head_before:
            # Once HEAD moved, never stage a second commit over an unrelated
            # change, even if the working files still match accepted content.
            if head.tree != accepted_tree:
                reason = "finalization branch tree differs from accepted graph content"
            elif head.parents != (request_head_before,) or head.subject != request.get("message"):
                reason = "finalization branch commit does not match requested parent and message"
            else:
                reason = None
            if reason:
                await self._record_failure(run_id, str(path), reason, head_before=head_before)
                raise RunFinalizationError(run_id, reason)
            # Git completed before its receipt committed. Reconcile the actual
            # branch tree into the missing receipt without running Git again.
            await self._complete(
                run_id,
                path,
                accepted_tree,
                head_before=request_head_before,
                head_after=head_before,
                commit_sha=head_before,
                created_commit=True,
            )
            return

        try:
            result = await asyncio.to_thread(
                commit_uncommitted_changes_or_raise,
                path,
                f"Finalize graph run {run_id}",
                expected_tree_sha=accepted_tree,
            )
            after = await self._verify_branch(run_id, path, head.ref)
            if after.commit != result.head_after or after.tree != accepted_tree:
                raise RunFinalizationError(
                    run_id, "finalized branch commit or tree differs from accepted graph content"
                )
        except (WorktreeCommitError, RunFinalizationError) as exc:
            await self._record_failure(run_id, str(path), str(exc), head_before=head_before)
            raise RunFinalizationError(run_id, str(exc)) from exc

        await self._complete(
            run_id,
            path,
            accepted_tree,
            head_before=result.head_before,
            head_after=result.head_after,
            commit_sha=result.commit_sha,
            created_commit=result.created_commit,
        )

    async def _record_failure(
        self,
        run_id: str,
        worktree_path: str,
        error: str,
        *,
        head_before: str | None = None,
    ) -> None:
        """Persist an explicit retryable failure, including precondition failures."""
        async with self._session_factory() as session:
            latest_failure = await session.scalar(
                select(EventV2Model.payload)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "run_worktree_commit_failed",
                    func.json_extract(EventV2Model.payload, "$.commit_type") == _COMMIT_TYPE,
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
            if latest_failure is not None and json.loads(latest_failure).get("error") == error:
                return
            await handle_fail_run_worktree_commit(
                FailRunWorktreeCommitCommand(
                    run_id=run_id,
                    task_id=_TASK_ID,
                    worktree_path=worktree_path,
                    commit_type=_COMMIT_TYPE,
                    message=f"Finalize graph run {run_id}",
                    error=error,
                    reason="graph_run_completion",
                    head_before=head_before,
                ),
                create_wired_event_store_v2(session),
                session,
            )
            await commit_with_event_outbox(session)

    async def _complete(
        self,
        run_id: str,
        path: Path,
        accepted_tree: str,
        *,
        head_before: str | None,
        head_after: str | None,
        commit_sha: str | None,
        created_commit: bool,
    ) -> None:
        async with self._session_factory() as session:
            if await self._has_receipt(session, run_id, accepted_tree):
                return
            await handle_complete_run_worktree_commit(
                CompleteRunWorktreeCommitCommand(
                    run_id=run_id,
                    task_id=_TASK_ID,
                    worktree_path=str(path),
                    commit_type=_COMMIT_TYPE,
                    message=f"Finalize graph run {run_id}",
                    created_commit=created_commit,
                    reason="graph_run_completion",
                    head_before=head_before,
                    head_after=head_after,
                    commit_sha=commit_sha,
                    accepted_tree_sha=accepted_tree,
                ),
                create_wired_event_store_v2(session),
                session,
            )
            await commit_with_event_outbox(session)

    @staticmethod
    async def _verify_branch(run_id: str, path: Path, expected: str | None) -> _BranchHead:
        try:
            head = await asyncio.to_thread(_branch_head, path)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RunFinalizationError(run_id, f"cannot read finalization branch: {exc}") from exc
        if expected is not None and head.ref != expected:
            raise RunFinalizationError(
                run_id, f"finalization branch differs: expected {expected}, found {head.ref}"
            )
        return head

    @staticmethod
    async def _expected_branch(session: AsyncSession, run_id: str) -> str | None:
        # Managed checkouts always use the run branch, including histories
        # predating the branch field on standalone baseline receipts.
        managed = await session.scalar(
            select(EventV2Model.position)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "run_worktree_creation_requested",
            )
            .limit(1)
        )
        if managed is not None:
            return f"refs/heads/orchestrator/run-{run_id}"
        return await session.scalar(
            select(func.json_extract(EventV2Model.payload, "$.branch_ref"))
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_finalization_baseline_accepted",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )

    @staticmethod
    async def _accepted_tree(session: AsyncSession, run_id: str) -> str | None:
        raw = await session.scalar(
            select(EventV2Model.payload)
            .where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                EventV2Model.event_type == "runner_execution_finalized",
            )
            .order_by(EventV2Model.version.desc())
            .limit(1)
        )
        if raw is None:
            return await GraphRunFinalizer._baseline_tree(session, run_id)
        decoded: object = json.loads(raw)
        if not isinstance(decoded, dict):
            return None
        event_payload = cast(dict[str, object], decoded).get("payload")
        tree = (
            cast(dict[str, object], event_payload).get("final_tree_sha")
            if isinstance(event_payload, dict)
            else None
        )
        return tree if isinstance(tree, str) else None

    @staticmethod
    async def _baseline_tree(session: AsyncSession, run_id: str) -> str | None:
        tree = await session.scalar(
            select(func.json_extract(EventV2Model.payload, "$.accepted_tree_sha"))
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_finalization_baseline_accepted",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
        return tree if isinstance(tree, str) and tree else None

    @staticmethod
    async def _has_receipt(session: AsyncSession, run_id: str, accepted_tree: str) -> bool:
        receipt_tree = await session.scalar(
            select(func.json_extract(EventV2Model.payload, "$.accepted_tree_sha"))
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "run_worktree_commit_completed",
                func.json_extract(EventV2Model.payload, "$.commit_type") == _COMMIT_TYPE,
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
        return receipt_tree == accepted_tree

    @staticmethod
    async def _latest_request(session: AsyncSession, run_id: str) -> dict[str, object] | None:
        raw = await session.scalar(
            select(EventV2Model.payload)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "run_worktree_commit_requested",
                func.json_extract(EventV2Model.payload, "$.commit_type") == _COMMIT_TYPE,
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
        if raw is None:
            return None
        decoded: object = json.loads(raw)
        return cast(dict[str, object], decoded) if isinstance(decoded, dict) else None


def _snapshot_worktree_tree(path: Path) -> str:
    """Hash current worktree content without altering the user's index."""
    with tempfile.TemporaryDirectory(prefix="graph-finalization-baseline-") as temporary:
        environment = os.environ.copy()
        environment["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
        for arguments in (("read-tree", "HEAD"), ("add", "-A")):
            subprocess.run(
                git_command(path, *arguments),
                close_fds=False,
                env=environment,
                capture_output=True,
                text=True,
                check=True,
            )
        result = subprocess.run(
            git_command(path, "write-tree"),
            close_fds=False,
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
