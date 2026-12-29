"""Make a test end when its time limit passes, whatever code is running then.

pytest-timeout raises its failure once, inside the code that happens to run. An
asyncio task keeps such an exception as its own result, and Pydantic turns one that
interrupts a Python serializer into a ``PydanticSerializationError``. The product then
records a failed execution and the test waits for work that nobody does any more, or
even passes. So this plugin repeats the interrupt until the failure leaves the test,
and it fails a test that ends in any other way after its limit.

pytest-timeout also stops the clock when a test fails. The cleanup of a failed test
gets the same limit again here, because interrupted work may refuse to be cancelled.
"""

from __future__ import annotations

import signal
from collections.abc import Generator
from types import FrameType
from typing import Any

import pytest

# Long enough for a test that is already ending to cancel its tasks undisturbed.
MAX_REPEAT_SECONDS = 5.0

_SETTINGS = pytest.StashKey[Any]()
_LIMIT_FAILURE = pytest.StashKey[BaseException]()


def _clock_is_running() -> bool:
    return signal.getitimer(signal.ITIMER_REAL)[0] > 0


@pytest.hookimpl(wrapper=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> Generator[None, object, object]:
    result = yield
    if not _clock_is_running():
        return result  # The limit runs in a thread, which ends the whole process.
    interrupt = signal.getsignal(signal.SIGALRM)
    assert callable(interrupt)

    def remember_interrupt(signum: int, frame: FrameType | None) -> None:
        __tracebackhide__ = True
        try:
            interrupt(signum, frame)
        except pytest.fail.Exception as failure:
            item.stash[_LIMIT_FAILURE] = failure
            raise

    item.stash[_SETTINGS] = settings
    signal.signal(signal.SIGALRM, remember_interrupt)
    repeat = min(settings.timeout, MAX_REPEAT_SECONDS)
    signal.setitimer(signal.ITIMER_REAL, settings.timeout, repeat)
    return result


def _take_limit_failure(item: pytest.Item) -> BaseException | None:
    """Return the failure of a limit that has passed, and stop repeating it."""
    failure = item.stash.get(_LIMIT_FAILURE, None)
    if failure is not None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        del item.stash[_LIMIT_FAILURE]
    return failure


def _end_with_limit_failure(item: pytest.Item) -> Generator[None, object, object]:
    try:
        result = yield
    except BaseException as outcome:
        failure = _take_limit_failure(item)
        if failure is None or failure is outcome or isinstance(outcome, KeyboardInterrupt):
            raise
        raise failure from outcome
    failure = _take_limit_failure(item)
    if failure is not None:
        raise failure
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, object, object]:
    return (yield from _end_with_limit_failure(item))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    return (yield from _end_with_limit_failure(item))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, object, object]:
    settings = item.stash.get(_SETTINGS, None)
    if settings is not None and not settings.func_only and not _clock_is_running():
        item.config.hook.pytest_timeout_set_timer(item=item, settings=settings)
    return (yield from _end_with_limit_failure(item))
