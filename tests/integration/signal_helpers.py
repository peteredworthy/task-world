"""Shared signal drain helpers for integration tests."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI

from orchestrator.workflow import InMemorySignalTransport
from orchestrator.workflow.service import WorkflowService
from orchestrator.workflow import SignalQueue, WorkflowSignal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def drain_signals(
    run_id: str,
    transport: InMemorySignalTransport,
    session: AsyncSession,
    service: WorkflowService,
    *,
    executor: Any | None = None,
) -> None:
    """Process all pending signals for a run.

    Graph lifecycle signals must be processed by the real SignalConsumer.
    """
    queue = SignalQueue(transport)
    signals = await queue.drain(run_id)

    for signal in signals:
        if signal.signal_type == WorkflowSignal.RUN_START:
            raise AssertionError("graph start signals require SignalConsumer")

        elif signal.signal_type == WorkflowSignal.PAUSE:
            raise AssertionError("graph pause signals require SignalConsumer")

        elif signal.signal_type == WorkflowSignal.RESUME:
            raise AssertionError("graph resume signals require SignalConsumer")

        elif signal.signal_type == WorkflowSignal.CANCEL:
            raise AssertionError("graph cancel signals require SignalConsumer")


# Type alias for the drain callable used in tests
DrainFn = Callable[[str], Coroutine[Any, Any, None]]


def make_drain_fn(app: FastAPI, transport: InMemorySignalTransport) -> DrainFn:
    """Build a drain callable bound to the app's session factory and transport.

    The returned coroutine function creates a fresh session + WorkflowService
    for each drain call, so it always sees committed state from previous API
    calls through the ASGI transport.

    Handles Phase 3 lifecycle signals (RUN_START, PAUSE, RESUME, CANCEL).

    """

    async def _drain(run_id: str) -> None:
        async with app.state.session_factory() as session:
            service_factory = getattr(app.state, "service_factory", None)
            if service_factory is not None:
                service = await service_factory(session)
            else:
                service = WorkflowService(
                    session,
                    signal_transport=transport,
                )
            await drain_signals(run_id, transport, session, service)

    return _drain
