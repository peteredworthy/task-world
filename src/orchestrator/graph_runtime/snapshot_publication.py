"""Snapshot-publication side effect owned by the graph outbox dispatcher."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from orchestrator.git import PreparedSnapshot, WorktreeError, confirm_or_publish_snapshot
from orchestrator.graph_runtime.outbox import OutboxItem


class SnapshotPublicationEffect:
    """Publish one exact, durable snapshot identity from an outbox item.

    The effect is deliberately independent of graph dispatch and owns no
    transaction or outbox acknowledgement.  The dispatcher remains the
    at-least-once coordinator: this object only performs the filesystem side
    effect, so a crash before acknowledgement safely redelivers the same CAS
    publication.
    """

    def __init__(
        self,
        *,
        worktree_path: str | Path,
        worktree_execution_lock: asyncio.Lock,
        run_worktree_boundary: Callable[..., Awaitable[Any]],
    ) -> None:
        self._worktree_path = str(worktree_path)
        self._worktree_execution_lock = worktree_execution_lock
        self._run_worktree_boundary = run_worktree_boundary

    async def dispatch(self, item: OutboxItem, *, worktree_lock_held: bool = False) -> None:
        """Apply the exact snapshot publication intent, with its existing lock."""
        if not worktree_lock_held:
            async with self._worktree_execution_lock:
                await self.dispatch(item, worktree_lock_held=True)
            return

        required = ("snapshot_id", "snapshot_ref", "commit_sha", "tree_sha")
        values = {key: item.payload.get(key) for key in required}
        if not all(isinstance(value, str) and value for value in values.values()):
            raise WorktreeError("snapshot publication has invalid durable identity")
        await self._run_worktree_boundary(
            confirm_or_publish_snapshot,
            self._worktree_path,
            PreparedSnapshot(
                id=str(values["snapshot_id"]),
                ref=str(values["snapshot_ref"]),
                commit_sha=str(values["commit_sha"]),
                tree_sha=str(values["tree_sha"]),
            ),
            lock_held=True,
        )
