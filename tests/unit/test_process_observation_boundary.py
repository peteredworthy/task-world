"""Conservative process inspection at the platform I/O boundary."""

import asyncio
import errno
from collections.abc import Callable

import psutil
import pytest

from orchestrator.graph_runtime import (
    ProcessQuiescenceError,
    RunnerProcessIdentity,
    RunnerProcessState,
    observe_reported_runner_process,
    stop_exact_runner_process,
    stop_reported_runner_process,
)

pytestmark = pytest.mark.graph_qualification


def _identity() -> RunnerProcessIdentity:
    return RunnerProcessIdentity(pid=123456789, create_time=1, command_sha256="scripted")


def _access_error(operation: str = "proc_cmdline", *, access_denied: bool = False) -> SystemError:
    error = SystemError(f"<built-in function {operation}> returned a result with an exception set")
    error.__cause__ = (
        psutil.AccessDenied(pid=123456789)
        if access_denied
        else PermissionError(errno.EACCES, "force permission denied (sysctl(KERN_PROCARGS2))")
    )
    return error


class ScriptedObservation:
    def __init__(self, *values: RunnerProcessState | SystemError) -> None:
        self.values = list(values)
        self.calls = 0

    def __call__(self, _identity: RunnerProcessIdentity) -> RunnerProcessState:
        self.calls += 1
        value = self.values.pop(0) if len(self.values) > 1 else self.values[0]
        if isinstance(value, SystemError):
            raise value
        return value


@pytest.mark.parametrize("operation", ("proc_cmdline", "proc_environ"))
@pytest.mark.parametrize("access_denied", (False, True))
def test_known_chained_platform_access_failure_is_unknown(
    operation: str,
    access_denied: bool,
) -> None:
    observer = ScriptedObservation(_access_error(operation, access_denied=access_denied))
    assert (
        observe_reported_runner_process(_identity(), observe=observer) is RunnerProcessState.UNKNOWN
    )


@pytest.mark.parametrize("kind", ("unrelated_message", "missing_cause", "unrelated_cause"))
def test_unrelated_system_error_is_not_suppressed(kind: str) -> None:
    error = _access_error()
    if kind == "unrelated_message":
        error.args = ("unrelated interpreter failure",)
    elif kind == "missing_cause":
        error.__cause__ = None
    else:
        error.__cause__ = ValueError("not an access failure")
    with pytest.raises(SystemError) as raised:
        observe_reported_runner_process(_identity(), observe=ScriptedObservation(error))
    assert raised.value is error


async def test_unknown_then_gone_uses_existing_exact_stop_contract() -> None:
    observer = ScriptedObservation(_access_error(), RunnerProcessState.GONE)
    await stop_reported_runner_process(_identity(), timeout_seconds=5, observe=observer)
    assert observer.calls == 2


async def test_persistent_unknown_refuses_exit() -> None:
    observer = ScriptedObservation(_access_error())
    clock = MonotonicClock()

    async def advance_to_deadline(_seconds: float) -> None:
        clock.value = 5
        await asyncio.sleep(0)

    async def stop_with_virtual_time(
        identity: RunnerProcessIdentity,
        *,
        timeout_seconds: float,
        observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    ) -> None:
        await stop_exact_runner_process(
            identity,
            timeout_seconds=timeout_seconds,
            observe=observe,
            monotonic=clock,
            sleep=advance_to_deadline,
        )

    with pytest.raises(ProcessQuiescenceError, match="unknown"):
        await stop_reported_runner_process(
            _identity(),
            timeout_seconds=5,
            observe=observer,
            stop=stop_with_virtual_time,
            monotonic=clock,
        )
    assert observer.calls >= 2


class MonotonicClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


async def test_stalled_injected_clock_cannot_extend_the_real_stop_deadline() -> None:
    clock = MonotonicClock()

    def unknown(_identity: RunnerProcessIdentity) -> RunnerProcessState:
        return RunnerProcessState.UNKNOWN

    async def never_wake(_seconds: float) -> None:
        await asyncio.Event().wait()

    with pytest.raises(ProcessQuiescenceError, match="state=unknown"):
        await stop_exact_runner_process(
            _identity(), timeout_seconds=0.1, observe=unknown, monotonic=clock, sleep=never_wake
        )
    assert clock.value == 0


async def test_deadline_expired_before_owned_stop_never_proves_exit() -> None:
    observer = ScriptedObservation(_access_error())
    calls = 0

    def elapsed_clock() -> float:
        nonlocal calls
        calls += 1
        return 0.0 if calls == 1 else 6.0

    with pytest.raises(ProcessQuiescenceError, match="unknown"):
        await stop_reported_runner_process(
            _identity(), timeout_seconds=5, observe=observer, monotonic=elapsed_clock
        )
    assert observer.calls == 0


class ScriptedStop:
    def __init__(self, clock: MonotonicClock, *, always_fail: bool = False) -> None:
        self.clock = clock
        self.always_fail = always_fail
        self.remaining: list[float] = []

    async def __call__(
        self,
        _identity: RunnerProcessIdentity,
        *,
        timeout_seconds: float,
        observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    ) -> None:
        self.remaining.append(timeout_seconds)
        self.clock.value += 2.0
        if self.always_fail or len(self.remaining) == 1:
            raise _access_error()


async def test_signal_reobservation_failure_retries_only_remaining_budget() -> None:
    clock = MonotonicClock()
    stop = ScriptedStop(clock)
    await stop_reported_runner_process(
        _identity(),
        timeout_seconds=5.0,
        monotonic=clock,
        stop=stop,
    )
    assert stop.remaining == pytest.approx([5.0, 3.0])


async def test_repeated_platform_failure_never_restarts_total_deadline() -> None:
    clock = MonotonicClock()
    stop = ScriptedStop(clock, always_fail=True)
    with pytest.raises(ProcessQuiescenceError, match="unknown"):
        await stop_reported_runner_process(
            _identity(),
            timeout_seconds=5.0,
            monotonic=clock,
            stop=stop,
        )
    assert stop.remaining == pytest.approx([5.0, 3.0, 1.0])


async def test_stop_preserves_unrelated_system_error() -> None:
    error = SystemError("unrelated stop failure")

    async def stop(
        _identity: RunnerProcessIdentity,
        *,
        timeout_seconds: float,
        observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    ) -> None:
        raise error

    with pytest.raises(SystemError) as raised:
        await stop_reported_runner_process(_identity(), stop=stop)
    assert raised.value is error


async def test_repeated_cancellation_joins_owned_stop_before_propagating() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    stopped = False

    async def stop(
        _identity: RunnerProcessIdentity,
        *,
        timeout_seconds: float,
        observe: Callable[[RunnerProcessIdentity], RunnerProcessState],
    ) -> None:
        nonlocal stopped
        started.set()
        await release.wait()
        stopped = True

    task = asyncio.create_task(stop_reported_runner_process(_identity(), stop=stop))
    try:
        await started.wait()
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        assert not stopped
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
