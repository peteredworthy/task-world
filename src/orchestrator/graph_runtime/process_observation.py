"""Conservative adaptation of platform process-inspection I/O failures."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import perf_counter
from typing import Protocol

import psutil

from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessIdentity,
    RunnerProcessState,
    join_tasks_through_cancellation,
    observe_runner_process,
    stop_exact_runner_process,
)


class _ExactProcessStop(Protocol):
    async def __call__(
        self,
        identity: RunnerProcessIdentity,
        *,
        timeout_seconds: float,
        observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    ) -> None: ...


def _is_process_inspection_access_error(error: SystemError) -> bool:
    message = str(error)
    if "returned a result with an exception set" not in message or not any(
        f"<built-in function {operation}>" in message
        for operation in ("proc_cmdline", "proc_environ")
    ):
        return False
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (PermissionError, psutil.AccessDenied)):
            return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


def observe_reported_runner_process(
    identity: RunnerProcessIdentity,
    *,
    observe: Callable[[RunnerProcessIdentity], RunnerProcessState] = observe_runner_process,
) -> RunnerProcessState:
    """Classify only the known psutil C-extension access failure as unknown."""
    try:
        return observe(identity)
    except SystemError as error:
        if not _is_process_inspection_access_error(error):
            raise
        return RunnerProcessState.UNKNOWN


async def stop_reported_runner_process(
    identity: RunnerProcessIdentity,
    *,
    timeout_seconds: float = 5.0,
    observe: Callable[[RunnerProcessIdentity], RunnerProcessState] = observe_runner_process,
    stop: _ExactProcessStop = stop_exact_runner_process,
    monotonic: Callable[[], float] = perf_counter,
) -> None:
    """Join the exact stop under one deadline, retaining ownership on cancel."""
    deadline = monotonic() + timeout_seconds
    owner = asyncio.create_task(
        _stop_with_observation_boundary(identity, deadline, observe, stop, monotonic)
    )
    try:
        await asyncio.shield(owner)
    except asyncio.CancelledError:
        try:
            await join_tasks_through_cancellation((owner,))
        finally:
            # A refused physical stop remains an explicit ownership failure,
            # including when this waiter was also cancelled.
            owner.result()
        raise


async def _stop_with_observation_boundary(
    identity: RunnerProcessIdentity,
    deadline: float,
    observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    stop: _ExactProcessStop,
    monotonic: Callable[[], float],
) -> None:
    def bounded_observation(candidate: RunnerProcessIdentity) -> RunnerProcessState:
        return observe_reported_runner_process(candidate, observe=observe)

    last_error: SystemError | None = None
    try:
        async with asyncio.timeout(max(0.0, deadline - monotonic())):
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ProcessQuiescenceError(
                        f"runner process exit is unconfirmed (pid={identity.pid}, state=unknown)"
                    ) from last_error
                try:
                    await stop(identity, timeout_seconds=remaining, observe=bounded_observation)
                    return
                except SystemError as error:
                    if not _is_process_inspection_access_error(error):
                        raise
                    # The protected signaller rechecks raw OS identity. A
                    # denied recheck cannot authorize a signal or prove exit;
                    # retry the exact guard using only its remaining budget.
                    last_error = error
                    await asyncio.sleep(min(0.01, max(0.0, deadline - monotonic())))
    except TimeoutError as error:
        raise ProcessQuiescenceError(
            f"runner process exit is unconfirmed (pid={identity.pid}, state=unknown)"
        ) from error
