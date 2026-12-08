"""Cancellation-safe process ownership for graph run-worktree mutations."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

from orchestrator.git import open_process_lock_file

_T = TypeVar("_T")


class WorktreeMutationCoordinator:
    """Serialize and drain mutations through a process-external file lock.

    Checkouts map to deterministic advisory-lock files in the fixed system
    temporary directory, independent of per-process TMPDIR. The identity
    remains stable even if a checkout disappears while an owner holds it.

    Once an operation owns a worktree, cancellation is delayed until its exact
    async task finishes.  Blocking Git work can therefore run in a worker
    thread without allowing the ownership lock to escape while that thread is
    still mutating the checkout.  Event persistence stays in the async task on
    the event-loop thread.
    """

    async def run(
        self,
        worktree_path: str | Path,
        operation: Callable[[], Awaitable[_T]],
        *,
        lock_file: str | Path | None = None,
    ) -> _T:
        """Run ``operation`` with exclusive, cancellation-safe checkout ownership."""
        async with self.hold(worktree_path, lock_file=lock_file):
            return await self._await_drained(asyncio.ensure_future(operation()))

    @asynccontextmanager
    async def hold(
        self, worktree_path: str | Path, *, lock_file: str | Path | None = None
    ) -> AsyncIterator[None]:
        """Own the checkout when the caller already handles cancellation and draining."""
        selected = (
            Path(lock_file)
            if lock_file is not None
            else await asyncio.to_thread(self._stable_gate_path, worktree_path)
        )
        descriptor = await self._open_and_acquire(selected, create_parent=lock_file is not None)
        try:
            yield
        finally:
            os.close(descriptor)

    @classmethod
    async def _open_and_acquire(cls, selected: Path, *, create_parent: bool) -> int:
        opening = asyncio.create_task(
            asyncio.to_thread(open_process_lock_file, selected, create_parent=create_parent)
        )
        try:
            descriptor = await asyncio.shield(opening)
        except asyncio.CancelledError:
            while not opening.done():
                try:
                    await asyncio.shield(opening)
                except asyncio.CancelledError:
                    continue
                except OSError:
                    break
            if not opening.cancelled() and opening.exception() is None:
                os.close(opening.result())
            raise
        try:
            await cls._acquire(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    @staticmethod
    async def _acquire(descriptor: int) -> None:
        """Wait asynchronously without occupying the shared worker pool."""
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                await asyncio.sleep(0.01)

    @staticmethod
    async def _await_drained(task: asyncio.Future[_T]) -> _T:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if task.done() and not task.cancelled():
                try:
                    task.result()
                except BaseException:
                    pass
            raise

    @staticmethod
    def _stable_gate_path(worktree_path: str | Path) -> Path:
        canonical_path = os.path.realpath(worktree_path)
        digest = hashlib.sha256(os.fsencode(canonical_path)).hexdigest()
        return Path("/tmp") / f"orchestrator-worktree-gate-{digest}.lock"
