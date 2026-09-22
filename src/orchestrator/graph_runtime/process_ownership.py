"""Process-local runner ownership for one graph runtime instance.

This module deliberately owns only in-process runner tasks and exact child
process identities. It is injected into dispatch and the API composition root;
durable lifecycle state remains in the graph projection and signal queue, never
in this registry.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import psutil

from orchestrator.graph_runtime.errors import ProcessQuiescenceError


class GraphProcessRegistry(Protocol):
    """Narrow recovery interface injected into graph dispatch."""

    def is_running(self, execution_id: str) -> bool: ...

    async def try_reattach(
        self,
        execution_id: str,
        callback: Callable[[list[dict[str, object]]], Awaitable[None]],
        worktree_execution_lock: asyncio.Lock,
    ) -> bool: ...


@dataclass
class ExecutionCancellation:
    """Mutable cancellation cause shared only by one local runner task."""

    runner_loss: bool = False
    retry_after_recovery: bool = False
    runner_cancel: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class RunnerProcessIdentity:
    """Exact child identity captured at the runner metadata boundary."""

    pid: int
    create_time: float
    command_sha256: str


def read_runner_process_identity(pid: int) -> RunnerProcessIdentity | None:
    """Return a reusable-PID-safe identity for a live non-zombie process."""
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        command = "\0".join(process.cmdline())
        return RunnerProcessIdentity(
            pid=pid,
            create_time=process.create_time(),
            command_sha256=hashlib.sha256(command.encode()).hexdigest(),
        )
    except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
        return None


def runner_process_identity_is_alive(identity: RunnerProcessIdentity) -> bool:
    """Return whether the exact PID/create-time/command identity still exists."""
    observed = read_runner_process_identity(identity.pid)
    return observed == identity


@runtime_checkable
class RunnerProcessOwner(GraphProcessRegistry, Protocol):
    """Local ownership hooks used for executions spawned by this dispatcher."""

    def reserve(
        self,
        run_id: str,
        execution_id: str,
        cancellation: ExecutionCancellation,
    ) -> None: ...

    def register(
        self,
        execution_id: str,
        task: asyncio.Task[None],
        cancellation: ExecutionCancellation,
    ) -> None: ...

    def release_reservation(
        self,
        execution_id: str,
        cancellation: ExecutionCancellation,
    ) -> None: ...

    def unregister(self, execution_id: str, task: asyncio.Task[None]) -> None: ...


class RunnerOwnedProcessRegistry:
    """Own only tasks created by this executor process.

    Current AgentRunner implementations expose neither a stable execution id nor
    an API to pause mutations and replace their callback closure. A prior
    runtime task therefore cannot safely be reattached: reporting it live would
    let it mutate the shared worktree outside the new executor lock. The
    registry records locally-created tasks and explicitly refuses cross-runtime
    reattachment so reconciliation uses durable recovery instead.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, tuple[str, asyncio.Task[None] | None, ExecutionCancellation]] = {}

    def reserve(
        self,
        run_id: str,
        execution_id: str,
        cancellation: ExecutionCancellation,
    ) -> None:
        existing = self._tasks.get(execution_id)
        if existing is not None:
            raise ProcessQuiescenceError(
                f"execution {execution_id} already has a live process owner"
            )
        self._tasks[execution_id] = (run_id, None, cancellation)

    def register(
        self,
        execution_id: str,
        task: asyncio.Task[None],
        cancellation: ExecutionCancellation,
    ) -> None:
        reserved = self._tasks.get(execution_id)
        if reserved is None or reserved[1:] != (None, cancellation):
            raise ProcessQuiescenceError(
                f"execution {execution_id} lost its reserved process owner"
            )
        self._tasks[execution_id] = (reserved[0], task, cancellation)

    def release_reservation(self, execution_id: str, cancellation: ExecutionCancellation) -> None:
        reserved = self._tasks.get(execution_id)
        if reserved is not None and reserved[1:] == (None, cancellation):
            self._tasks.pop(execution_id, None)

    def unregister(self, execution_id: str, task: asyncio.Task[None]) -> None:
        existing = self._tasks.get(execution_id)
        if existing is not None and existing[1] is task and task.done():
            self._tasks.pop(execution_id, None)

    def is_running(self, execution_id: str) -> bool:
        owner = self._tasks.get(execution_id)
        return owner is not None and (owner[1] is None or not owner[1].done())

    def has_run_owners(self, run_id: str) -> bool:
        """Return whether any reserved or running execution remains owned by a run."""
        return self.run_owner_count(run_id) > 0

    def run_owner_count(self, run_id: str) -> int:
        """Return the bounded number of exact execution owners for one run."""
        return sum(owner[0] == run_id for owner in self._tasks.values())

    def prepare_run_quiescence(
        self,
        run_id: str,
        runner_loss: bool,
        retry_after_recovery: bool,
    ) -> None:
        """Bind the lifecycle cause before outer-driver cancellation observes it."""
        for owner_run_id, _task, cancellation in self._tasks.values():
            if owner_run_id == run_id:
                cancellation.runner_loss = runner_loss
                cancellation.retry_after_recovery = retry_after_recovery

    async def quiesce_run(
        self,
        run_id: str,
        runner_loss: bool = True,
        retry_after_recovery: bool = False,
    ) -> None:
        """Cancel each exact runner owned for ``run_id`` before driver transfer."""
        self.prepare_run_quiescence(run_id, runner_loss, retry_after_recovery)
        execution_ids = [
            execution_id for execution_id, owner in self._tasks.items() if owner[0] == run_id
        ]
        for execution_id in execution_ids:
            await self._quiesce_execution(
                execution_id,
                runner_loss=runner_loss,
                retry_after_recovery=retry_after_recovery,
            )

    async def try_reattach(
        self,
        execution_id: str,
        callback: Callable[[list[dict[str, object]]], Awaitable[None]],
        worktree_execution_lock: asyncio.Lock,
    ) -> bool:
        del callback, worktree_execution_lock
        await self._quiesce_execution(
            execution_id,
            runner_loss=True,
            retry_after_recovery=False,
        )
        return False

    async def _quiesce_execution(
        self,
        execution_id: str,
        *,
        runner_loss: bool,
        retry_after_recovery: bool,
    ) -> None:
        owner = self._tasks.get(execution_id)
        if owner is None:
            return
        _, task, cancellation = owner
        if task is None:
            raise ProcessQuiescenceError(f"execution {execution_id} has no task for quiescence")
        if task.done():
            if self._tasks.get(execution_id) == owner:
                self._tasks.pop(execution_id, None)
            return
        if task is asyncio.current_task():
            raise ProcessQuiescenceError(
                f"execution {execution_id} cannot quiesce from its own task"
            )
        cancellation.runner_loss = runner_loss
        cancellation.retry_after_recovery = retry_after_recovery
        if cancellation.runner_cancel is not None:
            await cancellation.runner_cancel()
        task.cancel()
        # Do not time out this wait. A runner that catches cancellation remains
        # a worktree owner, so recovery must stay blocked rather than restore
        # concurrently with its mutations.
        waiter = asyncio.ensure_future(asyncio.gather(task, return_exceptions=True))
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            await asyncio.shield(waiter)
            raise
        finally:
            if task.done() and self._tasks.get(execution_id) == owner:
                self._tasks.pop(execution_id, None)
