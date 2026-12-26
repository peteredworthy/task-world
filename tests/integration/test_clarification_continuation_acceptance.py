"""Graph clarification continuation races through the real signal consumer."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    EventV2Model,
    RunModel,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import (
    GraphController,
    GraphLifecycleSignalAcceptor,
    GraphRunLifecycleService,
    GraphEventStore,
    graph_aggregate_id,
    read_graph_continuation_facts,
    read_graph_lifecycle_view,
)
from orchestrator.workflow import (
    EventSignalTransport,
    SignalConsumer,
    SignalQueue,
    WorkflowService,
    WorkflowSignal,
)
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    HoldingSubmitAgent,
    SubmitAgent,
    _create_graph_run,
    _driver,
    _init_repo,
    _routine,
)
from tests.integration.test_graph_runner_e2e import FixedClock, SequentialIds, _seed_active_run


async def _make_service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


def _signal_queue(session: AsyncSession) -> SignalQueue:
    return SignalQueue(EventSignalTransport(create_wired_event_store_v2(session)))


async def _seed_clarification_pause(
    factory: Any,
    tmp_path: Path,
    *,
    run_id: str,
    request_id: str,
) -> tuple[GraphController, int, str]:
    repo = tmp_path / run_id
    _init_repo(repo)
    routine = _routine()
    await _create_graph_run(factory, routine, run_id=run_id, repo=repo)
    await _seed_active_run(factory, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = AgentRunnerType.CLI_SUBPROCESS.value
        row.runner_config = {"command": "scripted", "model": "continuation-selected"}
        pause_signal = await _signal_queue(session).enqueue(
            run_id,
            WorkflowSignal.PAUSE,
            {
                "reason": "awaiting_user_input",
                "clarification_request_id": request_id,
            },
        )
        await commit_with_event_outbox(session)
    await SignalConsumer(factory, _make_service)._process_run(run_id)
    pause_position = pause_signal.id
    return (
        GraphController(factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False),
        pause_position,
        f"signal:{pause_position}",
    )


async def _enqueue_exact_resume(
    factory: Any,
    run_id: str,
    request_id: str,
    pause_position: int,
    obligation_id: str,
) -> int:
    async with factory() as session:
        signal = await _signal_queue(session).enqueue(
            run_id,
            WorkflowSignal.RESUME,
            {
                "source": "clarification_response",
                "clarification_request_id": request_id,
                "clarification_pause_position": pause_position,
                "clarification_pause_obligation_id": obligation_id,
                "expected_pause_reason": "awaiting_user_input",
            },
        )
        await commit_with_event_outbox(session)
        return signal.id


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_exact_clarification_redelivery_rearms_missing_owner_then_owned_delivery_noops(
    tmp_path: Path,
) -> None:
    """Restart redelivery repairs physical ownership without duplicating lifecycle edges."""
    engine = create_engine(str(tmp_path / "continuation-restart.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = "continuation-restart"
    request_id = "answered-restart"
    _, pause_position, obligation_id = await _seed_clarification_pause(
        factory, tmp_path, run_id=run_id, request_id=request_id
    )
    redelivery_payload = {
        "source": "clarification_response",
        "clarification_request_id": request_id,
        "clarification_pause_position": pause_position,
        "clarification_pause_obligation_id": obligation_id,
        "expected_pause_reason": "awaiting_user_input",
    }
    async with factory() as session:
        resume_signal = await _signal_queue(session).enqueue(
            run_id, WorkflowSignal.RESUME, redelivery_payload
        )
        await commit_with_event_outbox(session)

    initial_started = asyncio.Event()
    initial_release = asyncio.Event()
    initial_runs: list[str] = []

    async def apply_then_lose_owner(received_run_id: str) -> None:
        initial_runs.append(received_run_id)
        initial_started.set()
        await initial_release.wait()

    first = SignalConsumer(factory, _make_service, graph_runner=apply_then_lose_owner)
    await first._process_run(run_id)
    await asyncio.wait_for(initial_started.wait(), timeout=2)
    first_task = first._graph_driver_tasks.get(run_id)
    assert first_task is not None
    assert first.graph_driver_ownership(run_id).owned is True
    initial_release.set()
    await asyncio.wait_for(first_task, timeout=2)
    assert initial_runs == [run_id]
    assert first.graph_driver_ownership(run_id).owned is False
    async with factory() as session:
        applied_facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id=request_id
        )
    assert applied_facts.resume_edge_position is not None
    assert applied_facts.resume_receipt_position is not None

    async with factory() as session:
        redelivered_signal = await _signal_queue(session).enqueue(
            run_id, WorkflowSignal.RESUME, redelivery_payload
        )
        await commit_with_event_outbox(session)

    holding = HoldingSubmitAgent()
    driver = _driver(
        factory,
        repo=tmp_path / run_id,
        agents={"worker": holding, "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    driver_started = asyncio.Event()
    driver_release = asyncio.Event()
    restored_runs: list[str] = []

    async def run_driver(received_run_id: str) -> None:
        assert received_run_id == run_id
        restored_runs.append(received_run_id)
        driver_started.set()
        await driver_release.wait()
        await driver.run(received_run_id)

    second = SignalConsumer(factory, _make_service, graph_runner=run_driver)
    await second._process_run(run_id)
    await asyncio.wait_for(driver_started.wait(), timeout=2)
    assert second.graph_driver_ownership(run_id).owned is True

    async with factory() as session:
        duplicate_signal = await _signal_queue(session).enqueue(
            run_id, WorkflowSignal.RESUME, redelivery_payload
        )
        await commit_with_event_outbox(session)
    await second._process_run(run_id)
    assert second.graph_driver_ownership(run_id).owned is True
    async with factory() as session:
        after = await GraphEventStore(session).read_run(run_id)
        view = await read_graph_lifecycle_view(session, run_id)
        selected = await WorkflowService(session).get_run(run_id)
        facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id=request_id
        )
        durable = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        durable_graph = list(
            await session.scalars(
                select(EventV2Model).where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
        )
    lifecycle = [event for event in after if event.event_type == "run_lifecycle_changed"]
    accepted = [
        json.loads(event.payload)
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_accepted"
    ]
    resolved = [
        json.loads(event.payload)
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_resolved"
    ]
    resume_edges = [
        event for event in lifecycle if event.payload.get("continuation_request_id") == request_id
    ]
    assert view.status == "active"
    assert restored_runs == [run_id]
    assert sum(event.payload.get("to_state") == "paused" for event in lifecycle) == 1
    assert len(resume_edges) == 1
    canonical_resume_row = next(
        event
        for event in durable_graph
        if event.event_type == "run_lifecycle_changed"
        and json.loads(event.payload)["payload"].get("continuation_request_id") == request_id
    )
    assert facts.resume_edge_position == canonical_resume_row.position
    assert resume_edges[0].payload["trigger"] == f"signal:{resume_signal.id}"
    assert resume_edges[0].payload["continuation_pause_obligation_id"] == obligation_id
    accepted_rows = {
        json.loads(event.payload)["obligation_id"]: event
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_accepted"
    }
    resolved_rows = {
        json.loads(event.payload)["obligation_id"]: event
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_resolved"
    }
    assert facts.pause_receipt_position == resolved_rows[obligation_id].position
    assert facts.resume_receipt_position == resolved_rows[f"signal:{resume_signal.id}"].position
    for signal in (resume_signal, redelivered_signal, duplicate_signal):
        obligation = f"signal:{signal.id}"
        matching_acceptance = [item for item in accepted if item["obligation_id"] == obligation]
        matching_receipt = [item for item in resolved if item["obligation_id"] == obligation]
        assert len(matching_acceptance) == 1
        assert matching_acceptance[0]["signal_type"] == "resume"
        assert matching_acceptance[0]["payload"] == redelivery_payload
        assert json.loads(accepted_rows[obligation].payload)["enqueued_position"] == signal.id
        assert len(matching_receipt) == 1
        assert matching_receipt[0]["status"] == "applied"
        assert matching_receipt[0]["last_error"] is None
    assert selected.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert selected.agent_runner_config == {
        "command": "scripted",
        "model": "continuation-selected",
    }
    driver_release.set()
    holding.release.set()
    await asyncio.wait_for(second._graph_driver_tasks[run_id], timeout=2)
    await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_fast_answer_behind_unconsumed_clarification_pause_resumes_exact_pause(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "fast-answer.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    repo = tmp_path / "fast-answer"
    _init_repo(repo)
    run_id = "fast-answer"
    request_id = "answered-before-pause"
    routine = _routine()
    await _create_graph_run(factory, routine, run_id=run_id, repo=repo)
    await _seed_active_run(factory, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = AgentRunnerType.CLI_SUBPROCESS.value
        row.runner_config = {"command": "scripted", "model": "continuation-selected"}
        pause_signal = await _signal_queue(session).enqueue(
            run_id,
            WorkflowSignal.PAUSE,
            {"reason": "awaiting_user_input", "clarification_request_id": request_id},
        )
        await commit_with_event_outbox(session)
    async with factory() as session:
        assert await GraphRunLifecycleService(session).enqueue_clarification_resume(
            run_id, request_id
        )

    driven_runs: list[str] = []
    driver_release = asyncio.Event()

    async def run_driver(received_run_id: str) -> None:
        driven_runs.append(received_run_id)
        await driver_release.wait()

    consumer = SignalConsumer(factory, _make_service, graph_runner=run_driver)
    await consumer._process_run(run_id)
    await asyncio.sleep(0)
    assert driven_runs == [run_id]
    assert consumer.graph_driver_ownership(run_id).owned is True
    async with factory() as session:
        facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id=request_id
        )
        view = await read_graph_lifecycle_view(session, run_id)
        durable = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        graph_events = await GraphEventStore(session).read_run(run_id)
        selected = await WorkflowService(session).get_run(run_id)
        durable_graph = list(
            await session.scalars(
                select(EventV2Model).where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
        )
    assert view.status == "active"
    assert facts.pause_obligation_id == f"signal:{pause_signal.id}"
    assert facts.pause_receipt_position is not None
    assert facts.resume_edge_position is not None
    assert facts.resume_receipt_position is not None
    accepted_rows = [
        event for event in durable if event.event_type == "graph_lifecycle_obligation_accepted"
    ]
    resolved_rows = [
        event for event in durable if event.event_type == "graph_lifecycle_obligation_resolved"
    ]
    accepted = [json.loads(event.payload) for event in accepted_rows]
    resolved = [json.loads(event.payload) for event in resolved_rows]
    pause_acceptance = accepted[0]
    assert {key: value for key, value in pause_acceptance.items() if key != "timestamp"} == {
        "run_id": run_id,
        "obligation_id": f"signal:{pause_signal.id}",
        "signal_type": "pause",
        "enqueued_position": pause_signal.id,
        "payload": {
            "reason": "awaiting_user_input",
            "clarification_request_id": request_id,
        },
        "event_type": "graph_lifecycle_obligation_accepted",
    }
    resume_acceptance = next(item for item in accepted if item["signal_type"] == "resume")
    resume_id = resume_acceptance["obligation_id"]
    assert [item["obligation_id"] for item in accepted] == [
        f"signal:{pause_signal.id}",
        resume_id,
    ]
    assert resume_acceptance["payload"] == {
        "source": "clarification_response",
        "clarification_request_id": request_id,
        "clarification_pause_position": pause_signal.id,
        "clarification_pause_obligation_id": f"signal:{pause_signal.id}",
        "expected_pause_reason": "awaiting_user_input",
    }
    assert [(item["obligation_id"], item["status"]) for item in resolved] == [
        (f"signal:{pause_signal.id}", "applied"),
        (resume_id, "applied"),
    ]
    lifecycle = [event for event in graph_events if event.event_type == "run_lifecycle_changed"]
    assert sum(event.payload.get("to_state") == "paused" for event in lifecycle) == 1
    assert (
        sum(event.payload.get("continuation_request_id") == request_id for event in lifecycle) == 1
    )
    pause_edge = next(event for event in lifecycle if event.payload.get("to_state") == "paused")
    resume_edge = next(
        event for event in lifecycle if event.payload.get("continuation_request_id") == request_id
    )
    assert pause_edge.payload["lifecycle_obligation_id"] == f"signal:{pause_signal.id}"
    assert resume_edge.payload["trigger"] == resume_id
    resume_edge_row = next(
        row
        for row in durable_graph
        if row.event_type == "run_lifecycle_changed"
        and json.loads(row.payload)["payload"].get("continuation_request_id") == request_id
    )
    assert resume_edge_row.position == facts.resume_edge_position
    pause_receipt = next(
        row
        for row in resolved_rows
        if json.loads(row.payload)["obligation_id"] == f"signal:{pause_signal.id}"
    )
    resume_receipt = next(
        row for row in resolved_rows if json.loads(row.payload)["obligation_id"] == resume_id
    )
    assert pause_receipt.position == facts.pause_receipt_position
    assert resume_receipt.position == facts.resume_receipt_position
    assert selected.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert selected.agent_runner_config == {
        "command": "scripted",
        "model": "continuation-selected",
    }
    driver_release.set()
    await consumer.stop()
    await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_pending_stop_wins_over_exact_clarification_continuation(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "pending-stop.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = "pending-stop"
    request_id = "answered-before-stop"
    _, pause_position, obligation_id = await _seed_clarification_pause(
        factory, tmp_path, run_id=run_id, request_id=request_id
    )
    async with factory() as session:
        cancel_signal = await _signal_queue(session).enqueue(
            run_id,
            WorkflowSignal.CANCEL,
            {"reason": "operator_cancel"},
        )
        await commit_with_event_outbox(session)
    resume_position = await _enqueue_exact_resume(
        factory, run_id, request_id, pause_position, obligation_id
    )

    driver = _driver(
        factory,
        repo=tmp_path / run_id,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    consumer = SignalConsumer(factory, _make_service, graph_runner=driver.run)
    await consumer._process_run(run_id)
    async with factory() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id=request_id
        )
        durable = list(
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                )
            )
        )
        selected = await WorkflowService(session).get_run(run_id)
        graph_events = await GraphEventStore(session).read_run(run_id)
    assert view.status == "cancelled"
    assert facts.resume_edge_position is None
    assert consumer.graph_driver_ownership(run_id).owned is False
    accepted_rows = [
        event for event in durable if event.event_type == "graph_lifecycle_obligation_accepted"
    ]
    resolved_rows = [
        event for event in durable if event.event_type == "graph_lifecycle_obligation_resolved"
    ]
    accepted = [json.loads(event.payload) for event in accepted_rows]
    resolved = [json.loads(event.payload) for event in resolved_rows]
    cancel_obligation = f"signal:{cancel_signal.id}"
    resume_obligation = f"signal:{resume_position}"
    assert [
        item["obligation_id"]
        for item in accepted
        if item["obligation_id"] in {cancel_obligation, resume_obligation}
    ] == [
        cancel_obligation,
        resume_obligation,
    ]
    cancel_acceptance = next(
        item for item in accepted if item["obligation_id"] == cancel_obligation
    )
    assert cancel_acceptance["signal_type"] == "cancel"
    assert cancel_acceptance["enqueued_position"] == cancel_signal.id
    assert cancel_acceptance["payload"] == {"reason": "operator_cancel"}
    resume_acceptance = next(
        item for item in accepted if item["obligation_id"] == resume_obligation
    )
    assert resume_acceptance["signal_type"] == "resume"
    assert resume_acceptance["enqueued_position"] == resume_position
    assert resume_acceptance["payload"] == {
        "source": "clarification_response",
        "clarification_request_id": request_id,
        "clarification_pause_position": pause_position,
        "clarification_pause_obligation_id": obligation_id,
        "expected_pause_reason": "awaiting_user_input",
    }
    resume_receipts = [
        item for item in resolved if item["obligation_id"] == f"signal:{resume_position}"
    ]
    assert len(resume_receipts) == 1
    assert resume_receipts[0]["status"] == "applied"
    assert [
        (item["obligation_id"], item["status"], item["last_error"])
        for item in resolved
        if item["obligation_id"] in {cancel_obligation, resume_obligation}
    ] == [
        (cancel_obligation, "applied", None),
        (resume_obligation, "applied", None),
    ]
    assert [
        row.position
        for row in accepted_rows
        if json.loads(row.payload)["obligation_id"] in {cancel_obligation, resume_obligation}
    ] == sorted(
        row.position
        for row in accepted_rows
        if json.loads(row.payload)["obligation_id"] in {cancel_obligation, resume_obligation}
    )
    assert [
        row.position
        for row in resolved_rows
        if json.loads(row.payload)["obligation_id"] in {cancel_obligation, resume_obligation}
    ] == sorted(
        row.position
        for row in resolved_rows
        if json.loads(row.payload)["obligation_id"] in {cancel_obligation, resume_obligation}
    )
    lifecycle = [event for event in graph_events if event.event_type == "run_lifecycle_changed"]
    assert sum(event.payload.get("to_state") == "cancelled" for event in lifecycle) == 1
    assert not any(
        event.payload.get("continuation_request_id") == request_id for event in lifecycle
    )
    assert selected.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert selected.agent_runner_config == {"command": "scripted", "model": "continuation-selected"}
    await engine.dispose()


async def _assert_accepted_stop_between_continuation_evidence_and_append_wins_atomically(
    tmp_path: Path,
    stop_signal: str,
) -> None:
    """An accepted stop with an unchanged graph head fences automatic resume."""
    engine = create_engine(str(tmp_path / f"accepted-{stop_signal}-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = f"accepted-{stop_signal}-race"
    request_id = "answered-before-accepted-stop"
    _, pause_position, obligation_id = await _seed_clarification_pause(
        factory, tmp_path, run_id=run_id, request_id=request_id
    )
    resume_position = await _enqueue_exact_resume(
        factory, run_id, request_id, pause_position, obligation_id
    )
    accepted_stop_id = 10_000 if stop_signal == "pause" else 10_001
    graph_positions: list[tuple[int, int]] = []

    async def acceptance_barrier(target_run_id: str, inspected_position: int) -> None:
        assert target_run_id == run_id
        if graph_positions:
            return
        async with factory() as session:
            before = await GraphController(
                factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
            ).current_position(run_id)
            await GraphLifecycleSignalAcceptor().accept(
                session,
                run_id=run_id,
                signal_type=stop_signal,
                enqueued_position=accepted_stop_id,
                payload={"reason": "manual_pause"} if stop_signal == "pause" else {},
            )
            await commit_with_event_outbox(session)
            after = await GraphController(
                factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
            ).current_position(run_id)
        assert inspected_position == before == after
        graph_positions.append((before, after))

    driver_invocations: list[str] = []

    async def graph_runner(target_run_id: str) -> None:
        driver_invocations.append(target_run_id)

    consumer = SignalConsumer(
        factory,
        _make_service,
        graph_runner=graph_runner,
        graph_resume_acceptance_barrier=acceptance_barrier,
    )
    await consumer._process_run(run_id)
    await consumer._process_run(run_id)

    async with factory() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        graph_events = await GraphEventStore(session).read_run(run_id)
        durable = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
    serialized = [json.loads(row.payload) for row in durable]
    assert graph_positions and driver_invocations == []
    assert view.status == ("paused" if stop_signal == "pause" else "cancelled")
    assert not any(
        event.payload.get("continuation_request_id") == request_id
        for event in graph_events
        if event.event_type == "run_lifecycle_changed"
    )
    assert any(
        item.get("obligation_id") == f"signal:{resume_position}" and item.get("status") == "applied"
        for item in serialized
    )
    assert not any(
        item.get("obligation_id") == f"signal:{resume_position}" and item.get("status") == "blocked"
        for item in serialized
    )
    assert any(
        item.get("obligation_id") == f"signal:{accepted_stop_id}"
        and item.get("status") == "applied"
        for item in serialized
    )
    await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_accepted_pause_between_continuation_evidence_and_append_wins_atomically(
    tmp_path: Path,
) -> None:
    await _assert_accepted_stop_between_continuation_evidence_and_append_wins_atomically(
        tmp_path, "pause"
    )


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_accepted_cancel_between_continuation_evidence_and_append_wins_atomically(
    tmp_path: Path,
) -> None:
    await _assert_accepted_stop_between_continuation_evidence_and_append_wins_atomically(
        tmp_path, "cancel"
    )


async def _assert_graph_clarification_resume_preserves_newer_operator_pause(
    tmp_path: Path, intervention: str
) -> None:
    engine = create_engine(str(tmp_path / "continuation.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    repo = tmp_path / "repo"
    _init_repo(repo)
    run_id = "graph-continuation-race"
    routine = _routine()
    await _create_graph_run(factory, routine, run_id=run_id, repo=repo)
    await _seed_active_run(factory, run_id, FixedClock(), SequentialIds(), routine=routine)
    controller = GraphController(factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False)
    acceptor = GraphLifecycleSignalAcceptor()
    request_id = "clarification-race"
    pause_position = 41
    pause_obligation_id = f"signal:{pause_position}"
    prepared: list[str] = []
    driver_invocations: list[str] = []
    preposition_positions: list[int] = []
    acceptance_positions: list[int] = []

    async def make_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def graph_runner(target_run_id: str) -> None:
        driver_invocations.append(target_run_id)

    async def operator_pause() -> None:
        for _ in range(2):
            await controller.handle_command(
                run_id,
                await controller.current_position(run_id),
                "resume",
                {"trigger": "operator"},
            )
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id=run_id,
                signal_type="pause",
                enqueued_position=50,
                payload={"reason": "manual_pause"},
            )
            await session.commit()
        for _ in range(2):
            await controller.handle_command(
                run_id,
                await controller.current_position(run_id),
                "pause",
                {
                    "trigger": "manual_pause",
                    "lifecycle_obligation_id": "signal:50",
                },
            )
        async with factory() as session:
            await acceptor.mark_applied(session, "signal:50")
            await session.commit()

    async def prepare(target_run_id: str, _payload: dict[str, object] | None) -> bool:
        prepared.append(target_run_id)
        if intervention == "preparation":
            await operator_pause()
        return True

    async def acceptance_barrier(target_run_id: str, inspected_position: int) -> None:
        assert target_run_id == run_id
        acceptance_positions.append(inspected_position)
        if len(acceptance_positions) == 1:
            await operator_pause()

    async def preposition_barrier(target_run_id: str, observed_position: int) -> None:
        """Intervene after evidence read but before command position selection."""
        assert target_run_id == run_id
        preposition_positions.append(observed_position)
        if len(preposition_positions) == 1:
            async with factory() as barrier_session:
                # A real AsyncSession transaction establishes the deterministic
                # scheduling boundary before the competing controller writes.
                await barrier_session.execute(select(EventV2Model.position).limit(1))
            await operator_pause()

    try:
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id=run_id,
                signal_type="pause",
                enqueued_position=pause_position,
                payload={
                    "reason": "awaiting_user_input",
                    "clarification_request_id": request_id,
                },
            )
            await session.commit()
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "pause",
            {
                "trigger": "awaiting_user_input",
                "lifecycle_obligation_id": pause_obligation_id,
            },
        )
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "pause",
            {
                "trigger": "awaiting_user_input",
                "lifecycle_obligation_id": pause_obligation_id,
            },
        )
        async with factory() as session:
            await acceptor.mark_applied(session, pause_obligation_id)
            await session.commit()
            assert await GraphRunLifecycleService(session).enqueue_clarification_resume(
                run_id, request_id
            )
        if intervention == "before":
            await operator_pause()

        consumer = SignalConsumer(
            factory,
            make_service,
            graph_runner=graph_runner,
            workflow_preparer=prepare,
            graph_resume_preposition_barrier=(
                preposition_barrier if intervention == "preposition" else None
            ),
            graph_resume_acceptance_barrier=(
                acceptance_barrier if intervention == "acceptance" else None
            ),
        )
        await consumer._process_run(run_id)

        async with factory() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            graph_events = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                        EventV2Model.event_type == "run_lifecycle_changed",
                    )
                )
            )
            obligations = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type.in_(
                            (
                                "graph_lifecycle_obligation_accepted",
                                "graph_lifecycle_obligation_resolved",
                            )
                        ),
                    )
                )
            )
        assert view.status == "paused"
        assert view.pause_reason == "manual_pause"
        assert prepared == ([] if intervention == "before" else [run_id])
        assert len(preposition_positions) == (1 if intervention == "preposition" else 0)
        assert len(acceptance_positions) == (1 if intervention == "acceptance" else 0)
        assert driver_invocations == []
        assert not any(
            json.loads(event.payload)["payload"].get("continuation_request_id") == request_id
            for event in graph_events
        )
        serialized = [json.loads(event.payload) for event in obligations]
        assert not any(item.get("status") == "blocked" for item in serialized)
        assert any(
            item.get("obligation_id") == pause_obligation_id and item.get("status") == "applied"
            for item in serialized
        )
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_clarification_resume_preserves_operator_pause_before_preparation(
    tmp_path: Path,
) -> None:
    await _assert_graph_clarification_resume_preserves_newer_operator_pause(tmp_path, "before")


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_clarification_resume_preserves_operator_pause_during_preparation(
    tmp_path: Path,
) -> None:
    await _assert_graph_clarification_resume_preserves_newer_operator_pause(tmp_path, "preparation")


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_clarification_resume_revalidates_after_stale_position_retry(
    tmp_path: Path,
) -> None:
    """A manual pause after the last facts read wins the optimistic retry race."""
    await _assert_graph_clarification_resume_preserves_newer_operator_pause(tmp_path, "acceptance")


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_clarification_resume_does_not_borrow_newer_position_for_stale_evidence(
    tmp_path: Path,
) -> None:
    """Facts and expected graph position remain one optimistic observation."""
    await _assert_graph_clarification_resume_preserves_newer_operator_pause(tmp_path, "preposition")
