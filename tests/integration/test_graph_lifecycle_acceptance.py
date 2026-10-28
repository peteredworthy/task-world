"""Durable graph lifecycle signal acceptance and replay receipts."""

import json
import pytest
from sqlalchemy import event, func, select

from orchestrator.db import (
    EventV2Model,
    ProjectionRegistry,
    RunStateProjector,
    create_wired_event_store_v2,
    bootstrap_from_jsonl,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphLifecycleSignalAcceptor,
    has_pending_graph_stop,
    latest_graph_lifecycle_blocked_error,
    pending_graph_lifecycle_run_ids,
    read_graph_continuation_facts,
)
from orchestrator.graph import FakeClock, SequentialIdGenerator


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_lifecycle_ack_and_obligation_commit_or_rollback_together(tmp_path):
    engine = create_engine(tmp_path / "acceptance.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    acceptor = GraphLifecycleSignalAcceptor()
    try:
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="pause",
                enqueued_position=17,
                payload={"reason": "operator"},
            )
            await session.rollback()

        async with factory() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.event_type == "graph_lifecycle_obligation_accepted")
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.event_type == "signal_processed")
                )
                == 0
            )

            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="pause",
                enqueued_position=17,
                payload={"reason": "operator"},
            )
            await session.commit()
            assert await has_pending_graph_stop(session, "graph-run")

        async with factory() as session:
            pending = await acceptor.pending(session, "graph-run")
            assert len(pending) == 1
            assert pending[0].obligation_id == "signal:17"
            assert pending[0].signal_type == "pause"
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.event_type == "signal_processed")
                )
                == 1
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.event_type == "graph_lifecycle_obligation_accepted")
                )
                == 1
            )
            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="pause",
                enqueued_position=17,
                payload={"reason": "operator"},
            )
            await session.commit()

        async with factory() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.event_type == "signal_processed")
                )
                == 1
            )
            await acceptor.mark_applied(session, "signal:17")
            await acceptor.mark_applied(session, "signal:17")
            await session.commit()
            assert await acceptor.pending(session, "graph-run") == []
            assert not await has_pending_graph_stop(session, "graph-run")
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_lifecycle_obligation_survives_empty_database_bootstrap(tmp_path):
    source = create_engine(tmp_path / "source.db")
    restored = create_engine(tmp_path / "restored.db")
    await init_db(source)
    await init_db(restored)
    source_factory = create_session_factory(source)
    restored_factory = create_session_factory(restored)
    acceptor = GraphLifecycleSignalAcceptor()
    journal = tmp_path / "history.jsonl"
    try:
        async with source_factory() as session:
            from orchestrator.workflow import RunCreated

            await create_wired_event_store_v2(session).append(
                RunCreated(run_id="graph-run", repo_name="test")
            )
            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="cancel",
                enqueued_position=23,
                payload={"reason": "operator"},
            )
            await session.commit()
            rows = (
                await session.scalars(select(EventV2Model).order_by(EventV2Model.position))
            ).all()
            journal.write_text(
                "".join(
                    json.dumps(
                        {
                            "format_version": 1,
                            "position": row.position,
                            "aggregate_id": row.aggregate_id,
                            "event_type": row.event_type,
                            "timestamp": row.timestamp,
                            "payload": json.loads(row.payload),
                        }
                    )
                    + "\n"
                    for row in rows
                )
            )

        async with restored_factory() as session:
            registry = ProjectionRegistry()
            registry.register(RunStateProjector())
            await bootstrap_from_jsonl(session, journal, registry)
            await session.commit()
            pending = await acceptor.pending(session, "graph-run")
            assert [(item.obligation_id, item.signal_type) for item in pending] == [
                ("signal:23", "cancel")
            ]
            assert await pending_graph_lifecycle_run_ids(session) == ["graph-run"]
            assert await has_pending_graph_stop(session, "graph-run")
            await acceptor.mark_blocked(session, "signal:23", "owner still writing")
            await session.commit()
            assert await pending_graph_lifecycle_run_ids(session) == []
            assert await pending_graph_lifecycle_run_ids(session, include_blocked=True) == [
                "graph-run"
            ]
            assert await latest_graph_lifecycle_blocked_error(session, "graph-run") == (
                "owner still writing"
            )
            assert await has_pending_graph_stop(session, "graph-run")
            await acceptor.mark_applied(session, "signal:23")
            await session.commit()
            assert await pending_graph_lifecycle_run_ids(session, include_blocked=True) == []
            assert not await has_pending_graph_stop(session, "graph-run")
    finally:
        await source.dispose()
        await restored.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_continuation_facts_bind_repeated_reason_to_exact_pause_and_resume(tmp_path):
    engine = create_engine(tmp_path / "continuation-identity.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    controller = GraphController(factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False)
    acceptor = GraphLifecycleSignalAcceptor()
    run_id = "repeated-reason"

    async def command(name: str, payload: dict[str, object] | None = None) -> None:
        position = await controller.current_position(run_id)
        await controller.handle_command(run_id, position, name, payload)

    async def accept_pause(position: int, request_id: str) -> None:
        obligation_id = f"signal:{position}"
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id=run_id,
                signal_type="pause",
                enqueued_position=position,
                payload={
                    "reason": "awaiting_user_input",
                    "clarification_request_id": request_id,
                },
            )
            await session.commit()
        await command(
            "pause",
            {
                "trigger": "awaiting_user_input",
                "lifecycle_obligation_id": obligation_id,
            },
        )
        await command(
            "pause",
            {
                "trigger": "awaiting_user_input",
                "lifecycle_obligation_id": obligation_id,
            },
        )
        async with factory() as session:
            await acceptor.mark_applied(session, obligation_id)
            await session.commit()

    async def accept_resume(position: int, request_id: str, pause_id: str) -> None:
        obligation_id = f"signal:{position}"
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id=run_id,
                signal_type="resume",
                enqueued_position=position,
                payload={
                    "source": "clarification_response",
                    "clarification_request_id": request_id,
                    "clarification_pause_obligation_id": pause_id,
                },
            )
            await session.commit()
        for _ in range(2):
            await command(
                "resume",
                {
                    "trigger": obligation_id,
                    "continuation_request_id": request_id,
                    "continuation_pause_obligation_id": pause_id,
                },
            )
        async with factory() as session:
            await acceptor.mark_applied(session, obligation_id)
            await session.commit()

    try:
        await command("accept_run")
        await command("start")
        await accept_pause(17, "clarify-old")
        await accept_resume(18, "clarify-old", "signal:17")
        await accept_pause(19, "clarify-new")

        async with factory() as session:
            newest = await read_graph_continuation_facts(
                session, run_id, clarification_request_id="clarify-new"
            )
            stale = await read_graph_continuation_facts(
                session, run_id, clarification_request_id="clarify-old"
            )

        assert newest.pause_obligation_id == "signal:19"
        assert newest.pause_clarification_request_id == "clarify-new"
        assert newest.pause_edge_position is not None
        assert newest.pause_receipt_position is not None
        assert newest.accepted_resume_position is None
        assert stale.pause_obligation_id == "signal:19"
        assert stale.pause_clarification_request_id == "clarify-new"
        assert stale.accepted_resume_position is None
        assert stale.resume_edge_position is None
        assert stale.resume_receipt_position is None
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_latest_blocked_error_reads_one_current_receipt(tmp_path):
    engine = create_engine(tmp_path / "blocked.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    acceptor = GraphLifecycleSignalAcceptor()
    observed: list[str] = []

    def observe(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "events_v2" in statement:
            observed.append(statement.upper())

    try:
        async with factory() as session:
            for position in (11, 12):
                await acceptor.accept(
                    session,
                    run_id="graph-run",
                    signal_type="pause",
                    enqueued_position=position,
                    payload={},
                )
                await acceptor.mark_blocked(session, f"signal:{position}", f"error {position}")
            await acceptor.mark_applied(session, "signal:12")
            await session.commit()

        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        async with factory() as session:
            assert await latest_graph_lifecycle_blocked_error(session, "graph-run") == "error 11"
        assert observed
        assert all("LIMIT" in statement for statement in observed)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_stop_error_uses_current_stop_obligation_not_earlier_blocked_resume(tmp_path):
    engine = create_engine(tmp_path / "stop-error.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    acceptor = GraphLifecycleSignalAcceptor()
    try:
        async with factory() as session:
            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="resume",
                enqueued_position=11,
                payload={},
            )
            await acceptor.mark_blocked(session, "signal:11", "older resume failure")
            await acceptor.accept(
                session,
                run_id="graph-run",
                signal_type="pause",
                enqueued_position=12,
                payload={},
            )
            await session.commit()
            assert (
                await latest_graph_lifecycle_blocked_error(
                    session, "graph-run", signal_types=frozenset({"pause", "cancel"})
                )
                is None
            )
            await acceptor.mark_blocked(session, "signal:12", "current stop failure")
            await session.commit()
            assert (
                await latest_graph_lifecycle_blocked_error(
                    session, "graph-run", signal_types=frozenset({"pause", "cancel"})
                )
                == "current stop failure"
            )
            await acceptor.mark_applied(session, "signal:12")
            await session.commit()
            assert (
                await latest_graph_lifecycle_blocked_error(
                    session, "graph-run", signal_types=frozenset({"pause", "cancel"})
                )
                is None
            )
    finally:
        await engine.dispose()
