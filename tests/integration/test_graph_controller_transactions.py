from pathlib import Path
import os
import sqlite3

import pytest
from sqlalchemy import event

from orchestrator.db import (
    GraphOutboxModel,
    SqliteEventStore,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    SequentialIdGenerator,
    boundary_manifest_hash,
    run_state,
)
from orchestrator.graph_runtime import (
    GraphController,
    OutboxDispatcher,
    OutboxItem,
    StaleProjectionError,
    recover,
)
from orchestrator.graph_runtime.store import graph_aggregate_id
from orchestrator.graph_runtime.controller import RuntimeBoundaryCapability
from orchestrator.workflow import SignalEnqueued


async def test_graph_controller_write_commands_begin_immediate(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "graph-controller.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_statement(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        statements.append(statement)

    controller = GraphController(
        session_factory,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )

    await controller.handle_command("run-begin-immediate", 0, "accept_run")
    await engine.dispose()

    assert "BEGIN IMMEDIATE" in [statement.upper() for statement in statements]


async def test_pending_stop_signal_blocks_runner_baseline_at_controller_boundary(
    tmp_path: Path,
) -> None:
    """A durable stop intent denies baseline capture before a runner can start."""
    engine = create_engine(tmp_path / "graph-controller-pending-pause.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    boundary_capability = RuntimeBoundaryCapability()
    controller = GraphController(
        session_factory,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
        runtime_boundary_capability=boundary_capability,
    )
    run_id = "run-pending-pause"
    accepted = await controller.handle_command(run_id, 0, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    async with session_factory() as session:
        await SqliteEventStore(session).append(
            [SignalEnqueued(run_id=run_id, signal_type="pause", payload={})]
        )
        await session.commit()

    result = await controller.handle_runtime_boundary_command(
        run_id,
        started.projection_position,
        "record_runner_baseline",
        {
            "execution_id": "execution-1",
            "node_id": "node-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "lease_base_snapshot_id": "snapshot-1",
            "baseline_snapshot_id": "baseline-1",
            "baseline_snapshot_ref": "refs/orchestrator/snapshots/baseline-1",
            "baseline_commit_sha": "a" * 40,
            "baseline_tree_sha": "a" * 40,
            "boundary_hash": boundary_manifest_hash("a" * 40, []),
            "entries": [],
            "cache_roots": [],
        },
        boundary_capability,
    )
    assert [item.event_type for item in result.events] == ["command_rejected"]
    assert result.events[0].payload["reason"] == "run pause or cancel is pending"
    await engine.dispose()


async def test_pending_required_effect_blocks_graph_completion(tmp_path: Path) -> None:
    """The canonical complete command rechecks required effects transactionally."""
    engine = create_engine(tmp_path / "graph-controller-required-effect.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(
        session_factory,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    run_id = "run-required-effect"
    accepted = await controller.handle_command(run_id, 0, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    async with session_factory() as session:
        session.add(
            GraphOutboxModel(
                event_id="required-effect-event",
                run_id=run_id,
                kind="runner_recovery",
                payload={"execution_id": "execution-1"},
                status="pending",
                attempts=0,
                created_at=FakeClock().now(),
                updated_at=FakeClock().now(),
            )
        )
        await session.commit()

    result = await controller.handle_command(run_id, started.projection_position, "complete")
    assert [event.event_type for event in result.events] == ["command_rejected"]
    assert result.events[0].payload["reason"] == "required graph effects remain pending"
    assert (await controller.read_projection(run_id)).lifecycle.run_state == "active"
    await engine.dispose()


@pytest.mark.graph_qualification
async def test_required_effect_arriving_after_planning_blocks_completion_without_head_change(
    tmp_path: Path,
) -> None:
    """Outbox authority can change while the graph head remains unchanged."""
    db_path = tmp_path / "graph-controller-effect-race.db"
    engine = create_engine(db_path)
    await init_db(engine)
    session_factory = create_session_factory(engine)
    clock = FakeClock()
    run_id = "run-effect-race"
    controller = GraphController(
        session_factory, clock, SequentialIdGenerator(), auto_dispatch=False
    )
    accepted = await controller.handle_command(run_id, 0, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    injected = False

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _commit_required_effect_before_write_lock(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        nonlocal injected
        if injected or statement.upper() != "BEGIN IMMEDIATE":
            return
        injected = True
        with sqlite3.connect(db_path) as connection:
            position_before = connection.execute(
                "SELECT MAX(version) FROM events_v2 WHERE aggregate_id = ?",
                (graph_aggregate_id(run_id),),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO graph_outbox
                  (event_id, run_id, kind, payload, status, attempts, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "concurrent-required-effect",
                    run_id,
                    "runner_recovery",
                    '{"execution_id":"execution-1"}',
                    "pending",
                    0,
                    clock.now().isoformat(),
                    clock.now().isoformat(),
                ),
            )
            connection.commit()
            position_after = connection.execute(
                "SELECT MAX(version) FROM events_v2 WHERE aggregate_id = ?",
                (graph_aggregate_id(run_id),),
            ).fetchone()[0]
        assert position_before == position_after == started.projection_position

    try:
        result = await controller.handle_command(run_id, started.projection_position, "complete")
        assert injected
        assert [item.event_type for item in result.events] == ["command_rejected"]
        assert result.events[0].payload["reason"] == "required graph effects remain pending"
        assert run_state(await controller.read_projection(run_id)) == "active"
    finally:
        await engine.dispose()


async def test_paused_recovery_preserves_queued_agent_dispatch_until_resume(
    tmp_path: Path,
) -> None:
    """Paused recovery drains safe effects but delivers agent work after resume."""
    engine = create_engine(tmp_path / "graph-controller-paused-dispatch.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    clock = FakeClock()
    controller = GraphController(
        session_factory,
        clock,
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    run_id = "run-paused-dispatch"
    accepted = await controller.handle_command(run_id, 0, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    paused_once = await controller.handle_command(run_id, started.projection_position, "pause")
    paused = await controller.handle_command(run_id, paused_once.projection_position, "pause")
    assert run_state(await controller.read_projection(run_id)) == "paused"
    async with session_factory() as session:
        session.add(
            GraphOutboxModel(
                event_id="queued-agent-dispatch-event",
                run_id=run_id,
                kind="agent_dispatch",
                payload={"execution_id": "execution-1"},
                status="pending",
                attempts=0,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
        )
        await session.commit()

    class RecordingEffects:
        def __init__(self) -> None:
            self.dispatched: list[str] = []

        async def dispatch(self, item: OutboxItem) -> None:
            self.dispatched.append(item.kind)

    effects = RecordingEffects()
    dispatcher = OutboxDispatcher(session_factory, effects, clock)
    await recover(session_factory, dispatcher, run_id=run_id)
    async with session_factory() as session:
        row = await session.get(GraphOutboxModel, 1)
        assert row is not None and row.status == "pending"
    assert effects.dispatched == []

    resumed_once = await controller.handle_command(run_id, paused.projection_position, "resume")
    await controller.handle_command(run_id, resumed_once.projection_position, "resume")
    await recover(session_factory, dispatcher, run_id=run_id)
    async with session_factory() as session:
        row = await session.get(GraphOutboxModel, 1)
        assert row is not None and row.status == "completed"
    assert effects.dispatched == ["agent_dispatch"]
    await engine.dispose()


async def test_graph_controller_reads_run_before_taking_write_lock(tmp_path: Path) -> None:
    """The expensive read + projection rebuild must happen before BEGIN IMMEDIATE.

    Regression guard for the write-lock-hold-time incident: if ``read_run``
    (the full event-log read) is ever moved back inside the write
    transaction, this test fails because BEGIN IMMEDIATE will have already
    been issued by the time ``read_run`` runs.
    """
    engine = create_engine(tmp_path / "graph-controller-read-before-lock.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_statement(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        statements.append(statement.upper())

    controller = GraphController(
        session_factory,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    await controller.handle_command("run-read-before-lock", 0, "accept_run")
    await engine.dispose()

    begin_index = statements.index("BEGIN IMMEDIATE")
    pre_read_indexes = [
        index
        for index, statement in enumerate(statements)
        if statement.startswith("SELECT")
        and ("EVENTS_V2" in statement or "GRAPH_PROJECTION_SNAPSHOTS" in statement)
    ]
    assert pre_read_indexes
    assert min(pre_read_indexes) < begin_index


async def test_handle_command_raises_stale_projection_error_when_position_moves_before_write(
    tmp_path: Path,
) -> None:
    """A concurrent writer landing between the pre-read and the write txn must
    surface as StaleProjectionError, not silently overwrite/duplicate events.

    Simulates the race by appending a durable event via a second store/session
    right after this controller's pre-read returns, but before its own write
    transaction opens. The controller's cheap position re-check inside
    BEGIN IMMEDIATE must catch that the head moved.
    """
    db_path = tmp_path / "graph-controller-race.db"
    engine = create_engine(db_path)
    await init_db(engine)
    session_factory = create_session_factory(engine)
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    run_id = "run-race"

    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
    seeded = await controller.handle_command(run_id, 0, "accept_run")
    position = seeded.projection_position

    injected = {"done": False}

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _inject_race_before_write_lock(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        if injected["done"] or statement.upper() != "BEGIN IMMEDIATE":
            return
        injected["done"] = True
        event = EventEnvelope(
            event_id="racer-event",
            run_id=run_id,
            position=position + 1,
            event_type="lease_renewed",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=clock.now(),
            payload={},
        )
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                """
                INSERT INTO events_v2 (aggregate_id, version, event_type, payload, timestamp)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    graph_aggregate_id(run_id),
                    position + 1,
                    event.event_type,
                    event.model_dump_json(),
                    event.timestamp.isoformat(),
                ),
            )
            connection.commit()

    with pytest.raises(StaleProjectionError):
        await controller.handle_command(run_id, position, "start")

    await engine.dispose()


async def test_committed_command_returns_when_journal_retry_also_fails(tmp_path: Path) -> None:
    """A failed secondary journal sink cannot turn a committed command into a failure."""
    db_path = tmp_path / "graph-controller-journal-failure.db"
    engine = create_engine(db_path)
    await init_db(engine)
    session_factory = create_session_factory(engine)
    journal_parent = tmp_path / "journal-parent-file"
    journal_parent.write_text("not a directory")
    previous_path = os.environ.get("ORCHESTRATOR_EVENT_JOURNAL_PATH")
    os.environ["ORCHESTRATOR_EVENT_JOURNAL_PATH"] = str(journal_parent / "history.jsonl")
    try:
        controller = GraphController(
            session_factory,
            FakeClock(),
            SequentialIdGenerator(),
            auto_dispatch=False,
        )

        result = await controller.handle_command("run-journal-failure", 0, "accept_run")
    finally:
        if previous_path is None:
            del os.environ["ORCHESTRATOR_EVENT_JOURNAL_PATH"]
        else:
            os.environ["ORCHESTRATOR_EVENT_JOURNAL_PATH"] = previous_path

    assert result.projection_position == 1
    assert (
        await GraphController(
            session_factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        ).current_position("run-journal-failure")
        == 1
    )
    await engine.dispose()
