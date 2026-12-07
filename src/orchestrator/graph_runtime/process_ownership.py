"""Process-local runner ownership for one graph runtime instance.

This module owns the in-process runner tasks of this runtime. A runner is
alive while its task runs; process identities are kept only so a restarted
runtime can stop a process that outlived the previous server. It is injected into dispatch and the API composition root;
durable lifecycle state remains in the graph projection and signal queue, never
in this registry.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from time import perf_counter
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import psutil

from orchestrator.graph_runtime.errors import ProcessQuiescenceError

if TYPE_CHECKING:
    from orchestrator.workflow import GraphRunnerResourceSettlement


class GraphProcessRegistry(Protocol):
    """Narrow recovery interface injected into graph dispatch."""

    def is_running(self, execution_id: str) -> bool: ...

    async def quiesce_execution(self, execution_id: str) -> None: ...


@dataclass
class ExecutionCancellation:
    """Mutable cancellation cause shared only by one local runner task."""

    runner_loss: bool = False
    retry_after_recovery: bool = False
    runner_cancel: Callable[[], Awaitable[None]] | None = None
    runner_call_active: bool = False
    recovery_cleanup_task: asyncio.Task[None] | None = None
    quiescence_requested: bool = False
    runner_cancel_task: asyncio.Future[None] | None = None
    runner_returned_success: bool | None = None
    budget_exhaustion_reason: str | None = None
    resource_settlement: GraphRunnerResourceSettlement | None = None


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
        if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
            return None
        command = "\0".join(process.cmdline())
        return RunnerProcessIdentity(
            pid=pid,
            create_time=process.create_time(),
            command_sha256=hashlib.sha256(command.encode()).hexdigest(),
        )
    except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
        return None


class RunnerProcessState(StrEnum):
    """Whether the exact process identity is alive, gone, or uninspectable."""

    ALIVE = "alive"
    GONE = "gone"
    UNKNOWN = "unknown"


def observe_runner_process(identity: RunnerProcessIdentity) -> RunnerProcessState:
    """Inspect the exact identity without treating access denial as process exit."""
    try:
        process = psutil.Process(identity.pid)
        if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
            return RunnerProcessState.GONE
        command = "\0".join(process.cmdline())
        observed = RunnerProcessIdentity(
            pid=identity.pid,
            create_time=process.create_time(),
            command_sha256=hashlib.sha256(command.encode()).hexdigest(),
        )
    except (psutil.NoSuchProcess, psutil.ZombieProcess, ProcessLookupError):
        return RunnerProcessState.GONE
    except (psutil.AccessDenied, OSError):
        return RunnerProcessState.UNKNOWN
    if observed.create_time != identity.create_time:
        return RunnerProcessState.GONE
    # execv changes the command while preserving the same OS process. That
    # drift cannot prove exit and does not authorize signalling a stale hash.
    if observed.command_sha256 != identity.command_sha256:
        return RunnerProcessState.UNKNOWN
    return RunnerProcessState.ALIVE


def signal_exact_runner_process(identity: RunnerProcessIdentity, *, force: bool) -> bool:
    """Signal only the process whose PID, start time, and command still match."""
    try:
        process = psutil.Process(identity.pid)
        state = observe_runner_process(identity)
        if state is RunnerProcessState.UNKNOWN:
            raise ProcessQuiescenceError(
                f"cannot inspect exact runner process identity (pid={identity.pid})"
            )
        if state is RunnerProcessState.GONE:
            return False
        if force:
            process.kill()
        else:
            process.terminate()
        return True
    except (psutil.NoSuchProcess, psutil.ZombieProcess, ProcessLookupError):
        return False


async def stop_exact_runner_process(
    identity: RunnerProcessIdentity,
    *,
    timeout_seconds: float = 5.0,
    observe: Callable[[RunnerProcessIdentity], RunnerProcessState] = observe_runner_process,
    monotonic: Callable[[], float] = perf_counter,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Stop the reported root and return only after its exact identity is gone.

    Unknown observations are never exit evidence. They can occur briefly while
    a killed process exits, so allow the bounded observation window to resolve
    them. The real timeout remains a hard ceiling when the clock or sleep is
    injected. No descendants are discovered or signalled.
    """
    state = await asyncio.to_thread(observe, identity)
    if state is RunnerProcessState.GONE:
        return
    if state is RunnerProcessState.ALIVE:
        try:
            await asyncio.to_thread(signal_exact_runner_process, identity, force=True)
        except (psutil.AccessDenied, OSError) as exc:
            raise ProcessQuiescenceError(
                f"cannot stop exact runner process identity (pid={identity.pid})"
            ) from exc
    deadline = monotonic() + timeout_seconds
    try:
        async with asyncio.timeout(timeout_seconds):
            while True:
                if monotonic() >= deadline:
                    raise TimeoutError
                state = await asyncio.to_thread(observe, identity)
                if state is RunnerProcessState.GONE:
                    return
                await sleep(min(0.01, max(0.0, deadline - monotonic())))
    except TimeoutError as exc:
        raise ProcessQuiescenceError(
            f"runner process exit is unconfirmed (pid={identity.pid}, state={state.value})"
        ) from exc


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

    def __init__(
        self,
        *,
        graceful_stop_timeout_seconds: float = 5.0,
    ) -> None:
        if graceful_stop_timeout_seconds <= 0:
            raise ValueError("runner stop timeout must be positive")
        self._graceful_stop_timeout_seconds = graceful_stop_timeout_seconds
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
        if existing is not None:
            cancel_task = existing[2].runner_cancel_task
            if cancel_task is not None and (
                not cancel_task.done()
                or cancel_task.cancelled()
                or cancel_task.exception() is not None
            ):
                return
        if task.done() and not task.cancelled() and task.exception() is not None:
            # A wrapper error is not proof that a preparation process or
            # runner-owned descendant stopped. Retain the exact owner so a
            # lifecycle handoff cannot restore or reassign its worktree.
            return
        if (
            existing is not None
            and existing[1] is task
            and task.done()
            and not existing[2].quiescence_requested
        ):
            self._tasks.pop(execution_id, None)

    def is_running(self, execution_id: str) -> bool:
        return execution_id in self._tasks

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
                cancellation.quiescence_requested = True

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

    async def quiesce_execution(self, execution_id: str) -> None:
        """Join the exact local owner before another runtime uses its worktree.

        The owner or its exact cancellation cleanup task may capture after
        runner.execute unwinds. Neither can join while it may still write.
        """
        owner = self._tasks.get(execution_id)
        if owner is not None and (
            owner[1] is asyncio.current_task()
            or owner[2].recovery_cleanup_task is asyncio.current_task()
        ):
            if owner[2].runner_call_active:
                raise ProcessQuiescenceError(
                    f"execution {execution_id} runner is still active in its owner task"
                )
            cancel_task = owner[2].runner_cancel_task
            if cancel_task is not None and not cancel_task.done():
                raise ProcessQuiescenceError(
                    f"execution {execution_id} cancellation hook is still active"
                )
            if cancel_task is not None and (
                cancel_task.cancelled() or cancel_task.exception() is not None
            ):
                raise ProcessQuiescenceError(
                    f"execution {execution_id} cancellation hook did not confirm quiescence"
                )
            return
        await self._quiesce_execution(
            execution_id,
            runner_loss=True,
            retry_after_recovery=False,
        )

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
        if task is asyncio.current_task():
            raise ProcessQuiescenceError(
                f"execution {execution_id} cannot quiesce from its own task"
            )
        cancellation.runner_loss = runner_loss
        cancellation.retry_after_recovery = retry_after_recovery
        cancellation.quiescence_requested = True
        interrupted = False
        cancel_task = cancellation.runner_cancel_task
        if cancel_task is None and cancellation.runner_cancel is not None:
            cancel_task = asyncio.ensure_future(cancellation.runner_cancel())
            cancellation.runner_cancel_task = cancel_task
        # Cancellation may race a blocked runner.cancel() transport write. Start
        # both operations, then join both before releasing the worktree owner.
        # A timeout here would permit recovery to restore files while either
        # operation can still affect the execution.
        if not task.done():
            task.cancel()
        waiters: list[asyncio.Future[Any]] = [task]
        if cancel_task is not None:
            waiters.append(cancel_task)
        _done, pending, was_interrupted = await _wait_tasks_through_cancellation(
            waiters,
            self._graceful_stop_timeout_seconds,
        )
        interrupted |= was_interrupted
        if pending:
            raise ProcessQuiescenceError(
                f"runner wrapper or cancellation did not quiesce for execution {execution_id}"
            )
        # Both the wrapper and the runner-cancel callback have completed; only
        # now may the worktree owner be released.
        await join_tasks_through_cancellation(waiters)
        if cancel_task is not None and (
            cancel_task.cancelled() or cancel_task.exception() is not None
        ):
            raise ProcessQuiescenceError(f"runner cancellation failed for execution {execution_id}")
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                raise ProcessQuiescenceError(
                    f"execution {execution_id} owner failed before quiescence: {error}"
                ) from error
        if self._tasks.get(execution_id) == owner:
            self._tasks.pop(execution_id, None)
        if interrupted:
            raise asyncio.CancelledError


async def _await_through_cancellation(awaitable: Any) -> tuple[Any, bool]:
    """Complete an ownership cleanup operation despite repeated cancellation."""
    task = asyncio.ensure_future(awaitable)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    return task.result(), interrupted


async def _wait_tasks_through_cancellation(
    tasks: Sequence[asyncio.Future[Any]],
    timeout_seconds: float,
) -> tuple[set[asyncio.Future[Any]], set[asyncio.Future[Any]], bool]:
    (done, pending), interrupted = await _await_through_cancellation(
        asyncio.wait(tasks, timeout=timeout_seconds)
    )
    return done, pending, interrupted


async def join_tasks_through_cancellation(tasks: Sequence[asyncio.Future[Any]]) -> None:
    """Join owned tasks to completion even if this waiter is cancelled again.

    The caller still receives cancellation after all children are quiescent.
    This is for ownership cleanup only: it deliberately has no timeout and
    never treats task completion as domain success.
    """
    if not tasks:
        return
    waiter = asyncio.ensure_future(asyncio.gather(*tasks, return_exceptions=True))
    interrupted = False
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            interrupted = True
    # Retrieve the gather result so child exceptions do not become unobserved.
    waiter.result()
    if interrupted:
        raise asyncio.CancelledError
