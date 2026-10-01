"""Compound clarification ownership through durable production writers/readback."""

from datetime import UTC, datetime, timedelta

import pytest

from orchestrator.config import RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    SequentialIdGenerator,
    compile_routine,
    clarification_decisions_for_task,
)
from orchestrator.graph_runtime import (
    GraphEventStore,
    request_graph_clarification,
    answer_graph_clarification,
    read_graph_clarifications,
)
from orchestrator.workflow import (
    ClarificationConflictError,
    ClarificationQuestion,
    ClarificationAnswer,
    InMemorySignalTransport,
    SignalQueue,
)


@pytest.mark.graph_qualification
async def test_duplicate_step_local_tasks_ask_answer_and_replay_independently(tmp_path):
    routine = RoutineConfig(
        id="compound",
        name="Compound",
        steps=[
            StepConfig(id=step, title=step, tasks=[TaskConfig(id="T-01", title=step)])
            for step in ("S-01", "S-02")
        ],
    )
    events = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="compound")
    workers = [
        event.payload
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "worker"
    ]
    engine = create_engine(str(tmp_path / "compound.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    queue = SignalQueue(InMemorySignalTransport())
    now = datetime(2026, 9, 30, tzinfo=UTC)
    try:
        async with factory() as session:
            store = GraphEventStore(session)
            await store.append_events("compound", 0, events)
            leases = [
                EventEnvelope(
                    event_id=f"compound-lease-{index}",
                    run_id="compound",
                    position=len(events) + index + 1,
                    schema_version=1,
                    event_type="lease_granted",
                    actor=Actor(kind=ActorKind.SYSTEM, id="fixture-authority"),
                    timestamp=now,
                    payload={
                        "node_id": worker["node_id"],
                        "lease_id": f"lease-{index}",
                        "execution_id": worker["execution_id"],
                        "task_region_id": worker["task_region_id"],
                        "generation": 1,
                        "expires_at": (now + timedelta(seconds=60)).isoformat(),
                    },
                )
                for index, worker in enumerate(workers)
            ]
            await store.append_events("compound", len(events), leases)
            await session.commit()
        # Admission samples the injected request time, not only the cached active state.
        async with factory() as session:
            store = GraphEventStore(session)
            before_expired_request = await store.read_run("compound")
            with pytest.raises(ClarificationConflictError, match="expired"):
                await request_graph_clarification(
                    session,
                    queue,
                    run_id="compound",
                    node_id=workers[0]["node_id"],
                    task_id="T-01",
                    step_id="S-01",
                    execution_id=workers[0]["execution_id"],
                    attempt_num=1,
                    request_id="expired-request",
                    questions=[
                        ClarificationQuestion(id="q", question="Expired", question_type="free_text")
                    ],
                    requested_at=now + timedelta(seconds=61),
                )
            assert await store.read_run("compound") == before_expired_request
        for index, worker in enumerate(workers):
            async with factory() as session:
                await request_graph_clarification(
                    session,
                    queue,
                    run_id="compound",
                    node_id=worker["node_id"],
                    task_id="T-01",
                    step_id=worker["step_id"],
                    execution_id=worker["execution_id"],
                    attempt_num=1,
                    request_id=f"request-{index}",
                    questions=[
                        ClarificationQuestion(
                            id="q", question=worker["step_id"], question_type="free_text"
                        )
                    ],
                    requested_at=now,
                )
                await session.commit()
        for index, worker in enumerate(workers):
            async with factory() as session:
                await answer_graph_clarification(
                    session,
                    queue,
                    run_id="compound",
                    task_id="T-01",
                    step_id=worker["step_id"],
                    request_id=f"request-{index}",
                    answers=[
                        ClarificationAnswer(
                            question_id="q",
                            free_text=worker["step_id"],
                            answered_by="operator",
                            answered_at=now,
                        )
                    ],
                    responded_by="operator",
                    responded_at=now,
                )
                await session.commit()
        async with factory() as session:
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
                "compound", persist_checkpoint=False
            )
            for worker in workers:
                history = await read_graph_clarifications(
                    session, "compound", "T-01", step_id=worker["step_id"]
                )
                assert len(history) == 1
                decisions = clarification_decisions_for_task(
                    projection, "T-01", step_id=worker["step_id"]
                )
                assert len(decisions) == 1
                assert decisions[0]["decision"] == worker["step_id"]
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_request_rejects_contradictory_asking_step_identity(tmp_path):
    routine = RoutineConfig(
        id="mismatch",
        name="Mismatch",
        steps=[StepConfig(id="S-01", title="one", tasks=[TaskConfig(id="T-01", title="task")])],
    )
    events = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="mismatch")
    worker = next(
        event.payload
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "worker"
    )
    engine = create_engine(str(tmp_path / "mismatch.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            await GraphEventStore(session).append_events("mismatch", 0, events)
            await session.commit()
        async with factory() as session:
            with pytest.raises(ClarificationConflictError, match="ownership"):
                await request_graph_clarification(
                    session,
                    SignalQueue(InMemorySignalTransport()),
                    run_id="mismatch",
                    node_id=worker["node_id"],
                    task_id="T-01",
                    step_id="S-02",
                    execution_id=worker["execution_id"],
                    attempt_num=1,
                    request_id="wrong-step",
                    questions=[
                        ClarificationQuestion(
                            id="q", question="Wrong owner?", question_type="free_text"
                        )
                    ],
                    requested_at=datetime.now(UTC),
                )
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_new_question_without_current_execution_lease_is_rejected(tmp_path):
    routine = RoutineConfig(
        id="no-lease",
        name="No lease",
        steps=[StepConfig(id="S-01", title="step", tasks=[TaskConfig(id="T-01", title="task")])],
    )
    events = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="no-lease")
    worker = next(
        event.payload
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "worker"
    )
    engine = create_engine(str(tmp_path / "no-lease.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            await GraphEventStore(session).append_events("no-lease", 0, events)
            await session.commit()
        async with factory() as session:
            with pytest.raises(ClarificationConflictError, match="execution ownership"):
                await request_graph_clarification(
                    session,
                    SignalQueue(InMemorySignalTransport()),
                    run_id="no-lease",
                    node_id=worker["node_id"],
                    task_id="T-01",
                    step_id="S-01",
                    execution_id=worker["execution_id"],
                    attempt_num=1,
                    request_id="unowned-question",
                    questions=[
                        ClarificationQuestion(
                            id="q", question="Question", question_type="free_text"
                        )
                    ],
                    requested_at=datetime.now(UTC),
                )
            assert (
                await read_graph_clarifications(session, "no-lease", "T-01", step_id="S-01") == ()
            )
    finally:
        await engine.dispose()
