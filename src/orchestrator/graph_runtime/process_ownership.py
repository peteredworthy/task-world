"""Process-local runner ownership for one graph runtime instance.

This module deliberately owns only in-process runner tasks and exact child
process identities. It is injected into dispatch and the API composition root;
durable lifecycle state remains in the graph projection and signal queue, never
in this registry.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

import psutil

from orchestrator.graph_runtime.errors import ProcessQuiescenceError


class GraphProcessRegistry(Protocol):
    """Narrow recovery interface injected into graph dispatch."""

    def is_running(self, execution_id: str) -> bool: ...

    async def quiesce_execution(self, execution_id: str) -> None: ...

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
    runner_process_identity: RunnerProcessIdentity | None = None
    process_identity_required: bool = False
    runner_call_active: bool = False
    recovery_cleanup_task: asyncio.Task[None] | None = None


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


def runner_process_identity_is_alive(identity: RunnerProcessIdentity) -> bool:
    """Return whether the exact PID/create-time/command identity still exists."""
    observed = read_runner_process_identity(identity.pid)
    return observed == identity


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
    return RunnerProcessState.ALIVE if observed == identity else RunnerProcessState.GONE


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


def _wait_for_process_state(
    identity: RunnerProcessIdentity,
    timeout_seconds: float,
) -> RunnerProcessState:
    """Wait for the exact direct child to exit, then fall back to identity inspection."""
    state = observe_runner_process(identity)
    if state is not RunnerProcessState.ALIVE:
        return state
    try:
        psutil.Process(identity.pid).wait(timeout=timeout_seconds)
    except psutil.TimeoutExpired:
        return observe_runner_process(identity)
    except psutil.NoSuchProcess:
        return RunnerProcessState.GONE
    except psutil.Error:
        return RunnerProcessState.UNKNOWN
    return RunnerProcessState.GONE


async def quiesce_observed_runner_process(
    identity: RunnerProcessIdentity,
    *,
    terminate_timeout_seconds: float = 2.0,
) -> None:
    """Fence a durable exact process identity even after its local owner is lost."""
    state = await asyncio.to_thread(observe_runner_process, identity)
    if state is RunnerProcessState.UNKNOWN:
        raise ProcessQuiescenceError(
            f"cannot inspect persisted runner identity (pid={identity.pid})"
        )
    if state is RunnerProcessState.GONE:
        return
    await asyncio.to_thread(signal_exact_runner_process, identity, force=False)
    state = await asyncio.to_thread(_wait_for_process_state, identity, terminate_timeout_seconds)
    if state is RunnerProcessState.ALIVE:
        await asyncio.to_thread(signal_exact_runner_process, identity, force=True)
        state = await asyncio.to_thread(
            _wait_for_process_state, identity, terminate_timeout_seconds
        )
    if state is not RunnerProcessState.GONE:
        raise ProcessQuiescenceError(
            "persisted runner process did not reach verified exit "
            f"(pid={identity.pid}, state={state.value})"
        )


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
        terminate_timeout_seconds: float = 2.0,
    ) -> None:
        if graceful_stop_timeout_seconds <= 0 or terminate_timeout_seconds <= 0:
            raise ValueError("runner process escalation timeouts must be positive")
        self._graceful_stop_timeout_seconds = graceful_stop_timeout_seconds
        self._terminate_timeout_seconds = terminate_timeout_seconds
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
            cancellation = existing[2]
            if cancellation.process_identity_required:
                identity = cancellation.runner_process_identity
                if (
                    identity is None
                    or observe_runner_process(identity) is not RunnerProcessState.GONE
                ):
                    return
                cancellation.process_identity_required = False
            self._tasks.pop(execution_id, None)

    def is_running(self, execution_id: str) -> bool:
        # A completed wrapper is still a live owner when its reported child has
        # not been proven gone. This is the worktree/recovery fence.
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
        cancel_task: asyncio.Future[None] | None = None
        if cancellation.runner_cancel is not None:
            cancel_task = asyncio.ensure_future(cancellation.runner_cancel())
        # Cancellation may race a blocked runner.cancel() transport write. Start
        # both operations, then join both before releasing the worktree owner.
        # A timeout here would permit recovery to restore files while either
        # operation can still affect the execution.
        if not task.done():
            task.cancel()
        waiters: list[asyncio.Future[Any]] = [task]
        if cancel_task is not None:
            waiters.append(cancel_task)
        interrupted = False
        _done, pending, was_interrupted = await _wait_tasks_through_cancellation(
            waiters,
            self._graceful_stop_timeout_seconds,
        )
        interrupted |= was_interrupted
        identity = cancellation.runner_process_identity
        if cancellation.process_identity_required and identity is None:
            raise ProcessQuiescenceError(
                f"execution {execution_id} requires a process identity but none was retained"
            )
        if identity is not None:
            state, was_interrupted = await _await_through_cancellation(
                asyncio.to_thread(observe_runner_process, identity)
            )
            interrupted |= was_interrupted
            if state is RunnerProcessState.UNKNOWN:
                raise ProcessQuiescenceError(
                    f"cannot inspect exact runner process identity for execution {execution_id}"
                )
        else:
            state = RunnerProcessState.GONE
        if state is RunnerProcessState.ALIVE and identity is not None:
            _signalled, was_interrupted = await _await_through_cancellation(
                asyncio.to_thread(
                    signal_exact_runner_process,
                    identity,
                    force=False,
                )
            )
            interrupted |= was_interrupted
            _done, pending, was_interrupted = await _wait_tasks_through_cancellation(
                waiters,
                self._terminate_timeout_seconds,
            )
            interrupted |= was_interrupted
            state, was_interrupted = await _await_through_cancellation(
                asyncio.to_thread(
                    _wait_for_process_state,
                    identity,
                    self._terminate_timeout_seconds,
                )
            )
            interrupted |= was_interrupted
            if state is RunnerProcessState.UNKNOWN:
                raise ProcessQuiescenceError(
                    f"cannot verify runner process termination for execution {execution_id}"
                )
            if state is RunnerProcessState.ALIVE:
                _signalled, was_interrupted = await _await_through_cancellation(
                    asyncio.to_thread(
                        signal_exact_runner_process,
                        identity,
                        force=True,
                    )
                )
                interrupted |= was_interrupted
                _done, pending, was_interrupted = await _wait_tasks_through_cancellation(
                    waiters,
                    self._terminate_timeout_seconds,
                )
                interrupted |= was_interrupted
                state, was_interrupted = await _await_through_cancellation(
                    asyncio.to_thread(
                        _wait_for_process_state,
                        identity,
                        self._terminate_timeout_seconds,
                    )
                )
                interrupted |= was_interrupted
                if state is not RunnerProcessState.GONE:
                    raise ProcessQuiescenceError(
                        "runner process did not reach verified exit for execution "
                        f"{execution_id} (pid={identity.pid}, state={state.value}, "
                        f"kill_signalled={_signalled})"
                    )
        if pending:
            raise ProcessQuiescenceError(
                f"runner wrapper or cancellation did not quiesce for execution {execution_id}"
            )
        # The process is known gone, and both wrapper and runner-cancel callback
        # have completed. Only now may the worktree owner be released.
        await join_tasks_through_cancellation(waiters)
        if identity is not None:
            cancellation.process_identity_required = False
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
