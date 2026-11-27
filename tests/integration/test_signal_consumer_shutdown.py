"""Shutdown preserves ownership of in-flight graph lifecycle signals."""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model, create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import (
    GraphLifecycleSignalAcceptor,
    GraphRunLifecycleService,
    read_graph_lifecycle_view,
)
from orchestrator.workflow import SignalConsumer, WorkflowService
from tests.integration.test_graph_run_driver import (
    _create_graph_run,
    _create_service,
    _init_repo,
    _routine,
)
from tests.integration.test_graph_runner_e2e import FixedClock, SequentialIds, _seed_active_run


@pytest.mark.graph_qualification
async def test_shutdown_joins_start_preparation_before_releasing_driver_ownership(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "shutdown.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "shutdown-during-preparation"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    later_run_id = "start-enqueued-during-shutdown"
    await _create_graph_run(sessions, _routine(), run_id=later_run_id, repo=repo)
    preparing = asyncio.Event()
    release_preparation = asyncio.Event()
    preparation_joined = asyncio.Event()
    driver_started = asyncio.Event()
    driver_joined = asyncio.Event()

    async def prepare(_run_id: str, _payload: object = None) -> bool:
        preparing.set()
        try:
            await release_preparation.wait()
            return True
        finally:
            preparation_joined.set()

    async def graph_runner(_run_id: str) -> None:
        driver_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            driver_joined.set()

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=graph_runner,
        poll_interval=0.01,
    )
    await consumer.start()
    stop_task: asyncio.Task[None] | None = None
    recovered: SignalConsumer | None = None
    try:
        async with sessions() as session:
            await GraphRunLifecycleService(session).start_run(run_id)
        await asyncio.wait_for(preparing.wait(), timeout=10)
        stop_task = asyncio.create_task(consumer.stop())
        # Let the shutdown task reach its wait for owned signal processing.
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        assert not preparation_joined.is_set()
        async with sessions() as session:
            await GraphRunLifecycleService(session).start_run(later_run_id)
        release_preparation.set()
        await asyncio.wait_for(stop_task, timeout=10)
        assert preparation_joined.is_set()
        assert not consumer.graph_driver_ownership(run_id).owned
        if driver_started.is_set():
            assert driver_joined.is_set()
        await asyncio.sleep(0)
        assert not consumer.graph_driver_ownership(run_id).owned
        assert not await consumer.arm_graph_run(run_id, allow_unseeded=True)
        assert not driver_started.is_set()
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            pending = await GraphLifecycleSignalAcceptor().pending(session, run_id)
            later_processed = await session.scalar(
                select(EventV2Model.position).where(
                    EventV2Model.aggregate_id == later_run_id,
                    EventV2Model.event_type == "signal_processed",
                )
            )
        assert view.pending_activation
        assert [item.status for item in pending] == ["pending"]
        assert later_processed is None

        restarted_runs: set[str] = set()
        both_restarted = asyncio.Event()

        async def recovered_runner(recovered_run_id: str) -> None:
            restarted_runs.add(recovered_run_id)
            if len(restarted_runs) == 2:
                both_restarted.set()
            await asyncio.Event().wait()

        recovered = SignalConsumer(sessions, _create_service, graph_runner=recovered_runner)
        await recovered.start()
        await asyncio.wait_for(both_restarted.wait(), timeout=10)
        assert restarted_runs == {run_id, later_run_id}
    finally:
        release_preparation.set()
        if recovered is not None:
            await recovered.stop()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
        await asyncio.gather(*consumer._run_tasks.values(), return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_repeated_stop_cancellation_waits_for_preparation(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "cancelled-shutdown.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "cancelled-shutdown"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    preparing = asyncio.Event()
    release = asyncio.Event()
    joined = asyncio.Event()

    async def prepare(_run_id: str, _payload: object = None) -> bool:
        preparing.set()
        try:
            await release.wait()
            return True
        finally:
            joined.set()

    async def graph_runner(_run_id: str) -> None:
        await asyncio.Event().wait()

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=graph_runner,
        poll_interval=0.01,
    )
    await consumer.start()
    stop_task: asyncio.Task[None] | None = None
    second_stop: asyncio.Task[None] | None = None
    try:
        async with sessions() as session:
            await GraphRunLifecycleService(session).start_run(run_id)
        await asyncio.wait_for(preparing.wait(), timeout=10)
        stop_task = asyncio.create_task(consumer.stop())
        await asyncio.wait_for(consumer._stop_event.wait(), timeout=10)
        stop_task.cancel()
        await asyncio.sleep(0)
        stop_task.cancel()
        second_stop = asyncio.create_task(consumer.stop())
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        assert not second_stop.done()
        assert not joined.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop_task, timeout=10)
        await asyncio.wait_for(second_stop, timeout=10)
        assert joined.is_set()
        assert not consumer.graph_driver_ownership(run_id).owned
        async with sessions() as session:
            pending = await GraphLifecycleSignalAcceptor().pending(session, run_id)
        assert [item.status for item in pending] == ["pending"]
    finally:
        release.set()
        for task in (stop_task, second_stop):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_stop_joins_startup_redelivery_before_returning(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "startup-shutdown.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "startup-shutdown"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await GraphRunLifecycleService(session).start_run(run_id)
    preparing = asyncio.Event()
    release = asyncio.Event()
    joined = asyncio.Event()
    driver_started = asyncio.Event()

    async def prepare(_run_id: str, _payload: object = None) -> bool:
        preparing.set()
        try:
            await release.wait()
            return True
        finally:
            joined.set()

    async def graph_runner(_run_id: str) -> None:
        driver_started.set()

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=graph_runner,
    )
    first_start = asyncio.create_task(consumer.start())
    start_task: asyncio.Task[None] | None = None
    stop_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(preparing.wait(), timeout=10)
        start_task = asyncio.create_task(consumer.start())
        await asyncio.sleep(0)
        first_start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_start, timeout=10)
        stop_task = asyncio.create_task(consumer.stop())
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        assert not joined.is_set()
        release.set()
        await asyncio.wait_for(start_task, timeout=10)
        await asyncio.wait_for(stop_task, timeout=10)
        assert joined.is_set()
        assert not driver_started.is_set()
        assert not await consumer.arm_graph_run(run_id, allow_unseeded=True)
        async with sessions() as session:
            pending = await GraphLifecycleSignalAcceptor().pending(session, run_id)
        assert [item.status for item in pending] == ["pending"]
    finally:
        release.set()
        await asyncio.gather(first_start, return_exceptions=True)
        if start_task is not None:
            await asyncio.gather(start_task, return_exceptions=True)
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_cancelling_one_start_caller_does_not_cancel_shared_startup(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "shared-start.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    first_run, later_run = "shared-start-first", "shared-start-later"
    await _create_graph_run(sessions, _routine(), run_id=first_run, repo=repo)
    await _create_graph_run(sessions, _routine(), run_id=later_run, repo=repo)
    async with sessions() as session:
        await GraphRunLifecycleService(session).start_run(first_run)

    preparing = asyncio.Event()
    release = asyncio.Event()
    preparation_joined = asyncio.Event()
    first_driven = asyncio.Event()
    later_driven = asyncio.Event()

    async def prepare(run_id: str, _payload: object = None) -> bool:
        if run_id == first_run:
            preparing.set()
            try:
                await release.wait()
            finally:
                preparation_joined.set()
        return True

    async def graph_runner(run_id: str) -> None:
        (first_driven if run_id == first_run else later_driven).set()
        await asyncio.Event().wait()

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=graph_runner,
        poll_interval=0.01,
    )
    first_start = asyncio.create_task(consumer.start())
    second_start: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(preparing.wait(), timeout=10)
        second_start = asyncio.create_task(consumer.start())
        await asyncio.sleep(0)
        first_start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_start, timeout=10)
        await asyncio.sleep(0)
        assert not preparation_joined.is_set()
        assert not second_start.done()
        release.set()
        await asyncio.wait_for(second_start, timeout=10)
        await asyncio.wait_for(first_driven.wait(), timeout=10)
        await consumer.start()
        assert consumer.graph_driver_ownership(first_run).generation == 1
        async with sessions() as session:
            await GraphRunLifecycleService(session).start_run(later_run)
        await asyncio.wait_for(later_driven.wait(), timeout=10)
    finally:
        release.set()
        await asyncio.gather(first_start, return_exceptions=True)
        if second_start is not None:
            await asyncio.gather(second_start, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_failed_startup_can_retry_the_durable_signal(tmp_path: Path) -> None:
    class StartupFailure(RuntimeError):
        pass

    engine = create_engine(tmp_path / "retry-start.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "retry-start"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await GraphRunLifecycleService(session).start_run(run_id)
    service_calls = 0
    driven = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        nonlocal service_calls
        service_calls += 1
        if service_calls == 1:
            raise StartupFailure("temporary startup service failure")
        return await _create_service(session)

    async def graph_runner(_run_id: str) -> None:
        driven.set()
        await asyncio.Event().wait()

    consumer = SignalConsumer(sessions, create_service, graph_runner=graph_runner)
    try:
        with pytest.raises(StartupFailure, match="temporary startup service failure"):
            await consumer.start()
        async with sessions() as session:
            processed = await session.scalar(
                select(EventV2Model.position).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_processed",
                )
            )
        assert processed is None
        await consumer.start()
        await asyncio.wait_for(driven.wait(), timeout=10)
        assert consumer.graph_driver_ownership(run_id).owned
    finally:
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_unobserved_startup_failure_can_be_retried(tmp_path: Path) -> None:
    class StartupFailure(RuntimeError):
        pass

    engine = create_engine(tmp_path / "orphaned-start-failure.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "orphaned-start-failure"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await GraphRunLifecycleService(session).start_run(run_id)
    service_started = asyncio.Event()
    release = asyncio.Event()
    failed = asyncio.Event()
    driven = asyncio.Event()
    service_calls = 0

    async def create_service(session: AsyncSession) -> WorkflowService:
        nonlocal service_calls
        service_calls += 1
        if service_calls == 1:
            service_started.set()
            await release.wait()
            failed.set()
            raise StartupFailure("startup failed after its caller left")
        return await _create_service(session)

    async def graph_runner(_run_id: str) -> None:
        driven.set()
        await asyncio.Event().wait()

    consumer = SignalConsumer(sessions, create_service, graph_runner=graph_runner)
    caller = asyncio.create_task(consumer.start())
    try:
        await asyncio.wait_for(service_started.wait(), timeout=10)
        startup_task = consumer._startup_task
        assert startup_task is not None
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, timeout=10)
        release.set()
        await asyncio.wait_for(failed.wait(), timeout=10)
        done, _ = await asyncio.wait({startup_task}, timeout=10)
        assert done == {startup_task}
        await consumer.start()
        await asyncio.wait_for(driven.wait(), timeout=10)
        assert consumer.graph_driver_ownership(run_id).owned
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_shutdown_does_not_begin_handler_after_service_lookup(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "service-shutdown.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "service-shutdown"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    service_lookup = asyncio.Event()
    release = asyncio.Event()
    prepared = asyncio.Event()
    calls = 0

    async def create_service(session: AsyncSession) -> WorkflowService:
        nonlocal calls
        calls += 1
        if calls == 2:
            service_lookup.set()
            await release.wait()
        return await _create_service(session)

    async def prepare(_run_id: str, _payload: object = None) -> bool:
        prepared.set()
        return True

    consumer = SignalConsumer(
        sessions,
        create_service,
        workflow_preparer=prepare,
        poll_interval=0.01,
    )
    await consumer.start()
    stop_task: asyncio.Task[None] | None = None
    try:
        async with sessions() as session:
            await GraphRunLifecycleService(session).start_run(run_id)
        await asyncio.wait_for(service_lookup.wait(), timeout=10)
        stop_task = asyncio.create_task(consumer.stop())
        await asyncio.wait_for(consumer._stop_event.wait(), timeout=10)
        release.set()
        await asyncio.wait_for(stop_task, timeout=10)
        assert not prepared.is_set()
        async with sessions() as session:
            pending = await GraphLifecycleSignalAcceptor().pending(session, run_id)
        assert [item.status for item in pending] == ["pending"]
    finally:
        release.set()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


async def _assert_stop_joins_lifecycle_quiescence(tmp_path: Path, signal: str) -> None:
    engine = create_engine(tmp_path / f"{signal}-shutdown.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = f"{signal}-shutdown"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    quiescing = asyncio.Event()
    release = asyncio.Event()
    joined = asyncio.Event()

    async def quiesce(_run_id: str, _runner_loss: bool, _retry: bool) -> None:
        quiescing.set()
        try:
            await release.wait()
        finally:
            joined.set()

    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_execution_quiescer=quiesce,
        poll_interval=0.01,
    )
    await consumer.start()
    stop_task: asyncio.Task[None] | None = None
    try:
        async with sessions() as session:
            lifecycle = GraphRunLifecycleService(session)
            if signal == "pause":
                await lifecycle.pause_run(run_id)
            else:
                await lifecycle.cancel_run(run_id)
        await asyncio.wait_for(quiescing.wait(), timeout=10)
        stop_task = asyncio.create_task(consumer.stop())
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        assert not joined.is_set()
        if signal == "pause":
            # The later signal must remain behind the already accepted PAUSE.
            async with sessions() as session:
                await GraphRunLifecycleService(session).cancel_run(run_id)
        release.set()
        await asyncio.wait_for(stop_task, timeout=10)
        assert joined.is_set()
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            pending = await GraphLifecycleSignalAcceptor().pending(session, run_id)
            events = list(
                await session.scalars(
                    select(EventV2Model)
                    .where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type.in_(("signal_enqueued", "signal_processed")),
                    )
                    .order_by(EventV2Model.position)
                )
            )
        assert view.run_state == {"pause": "paused", "cancel": "cancelled"}[signal]
        assert pending == []
        enqueued = [event.position for event in events if event.event_type == "signal_enqueued"]
        processed = [
            json.loads(event.payload)["enqueued_position"]
            for event in events
            if event.event_type == "signal_processed"
        ]
        assert processed == enqueued[:1]
        if signal == "pause":
            assert len(enqueued) == 2
            recovered = SignalConsumer(sessions, _create_service)
            await recovered.start()
            try:
                async with sessions() as session:
                    view = await read_graph_lifecycle_view(session, run_id)
                    events = list(
                        await session.scalars(
                            select(EventV2Model)
                            .where(
                                EventV2Model.aggregate_id == run_id,
                                EventV2Model.event_type == "signal_processed",
                            )
                            .order_by(EventV2Model.position)
                        )
                    )
                assert view.status == "cancelled"
                assert [json.loads(event.payload)["enqueued_position"] for event in events] == (
                    enqueued
                )
            finally:
                await recovered.stop()
    finally:
        release.set()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_stop_joins_pause_and_redelivers_later_cancel_in_fifo_order(tmp_path: Path) -> None:
    await _assert_stop_joins_lifecycle_quiescence(tmp_path, "pause")


@pytest.mark.graph_qualification
async def test_stop_joins_in_flight_cancel(tmp_path: Path) -> None:
    await _assert_stop_joins_lifecycle_quiescence(tmp_path, "cancel")
