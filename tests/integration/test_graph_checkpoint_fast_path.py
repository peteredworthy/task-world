"""Runtime checkpoint reads remain bounded and coherent under concurrent writes."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, text

from orchestrator.db import (
    GraphProjectionCheckpointModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    PROJECTION_SCHEMA_VERSION,
    Actor,
    ActorKind,
    EventEnvelope,
    node_states_view,
)
from orchestrator.graph_runtime import GraphEventStore, GraphReadModelUnavailable

pytestmark = pytest.mark.graph_qualification


def _node(run_id: str, node_id: str) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"event-{node_id}",
        run_id=run_id,
        position=-1,
        event_type="node_created",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload={"node_id": node_id, "kind": "worker", "state": "planned"},
    )


async def _seed(sessions: Any, run_id: str) -> None:
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, [_node(run_id, "first")])
        await session.commit()


def _write_from_independent_process(
    db_path: Path, run_id: str, ready: Any, write_now: Any, done: Any
) -> None:
    async def write() -> None:
        other_engine = create_engine(db_path)
        try:
            await init_db(other_engine)
            ready.set()
            if not await asyncio.to_thread(write_now.wait, 15):
                raise AssertionError("reader did not start its authority query")
            async with create_session_factory(other_engine)() as session:
                await GraphEventStore(session).append_events(run_id, 1, [_node(run_id, "second")])
                await session.commit()
        finally:
            await other_engine.dispose()

    try:
        asyncio.run(write())
    finally:
        ready.set()
        done.set()


async def test_current_runtime_checkpoint_needs_only_one_bounded_select(tmp_path: Path) -> None:
    """A current checkpoint and its authority head are read together."""
    engine = create_engine(tmp_path / "current.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "current-checkpoint"
    await _seed(sessions, run_id)
    statements: list[str] = []

    def capture(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with sessions() as session:
            projection, tail, position = await GraphEventStore(session).load_projection_with_tail(
                run_id
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
        await engine.dispose()

    assert node_states_view(projection) == {"first": "planned"}
    assert tail == []
    assert position == 1
    assert len(statements) == 1, statements


async def test_checkpoint_read_is_coherent_when_independent_writer_commits(tmp_path: Path) -> None:
    """The returned head and checkpoint come from one SQLite read snapshot."""
    db_path = tmp_path / "concurrent.db"
    engine = create_engine(db_path)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "concurrent-checkpoint"
    await _seed(sessions, run_id)
    process_context = multiprocessing.get_context("spawn")
    writer_ready = process_context.Event()
    write_now = process_context.Event()
    writer_done = process_context.Event()
    observed: list[str] = []
    writer = process_context.Process(
        target=_write_from_independent_process,
        args=(db_path, run_id, writer_ready, write_now, writer_done),
    )
    writer.start()

    def commit_after_authority_query(
        _conn: object, _cursor: object, statement: str, *_rest: object
    ) -> None:
        lowered = statement.lower()
        if not observed and all(part in lowered for part in ("count(", "events_v2", "version")):
            observed.append(statement)
            write_now.set()
            assert writer_done.wait(15), "independent writer did not commit"

    try:
        assert await asyncio.to_thread(writer_ready.wait, 15)
        event.listen(engine.sync_engine, "after_cursor_execute", commit_after_authority_query)
        try:
            async with sessions() as session:
                projection, tail, position = await GraphEventStore(
                    session
                ).load_projection_with_tail(run_id)
        finally:
            event.remove(engine.sync_engine, "after_cursor_execute", commit_after_authority_query)
        assert observed
        assert position == 1
        assert tail == []
        assert node_states_view(projection) == {"first": "planned"}
    finally:
        write_now.set()
        await asyncio.to_thread(writer.join, 15)
        if writer.is_alive():
            writer.terminate()
            await asyncio.to_thread(writer.join, 15)
        await engine.dispose()

    assert writer.exitcode == 0
    fresh_engine = create_engine(db_path)
    try:
        async with create_session_factory(fresh_engine)() as session:
            fresh, fresh_tail, fresh_position = await GraphEventStore(
                session
            ).load_projection_with_tail(run_id)
        assert fresh_position == 2
        assert fresh_tail == []
        assert node_states_view(fresh) == {"first": "planned", "second": "planned"}
    finally:
        await fresh_engine.dispose()


async def test_invalid_current_checkpoint_is_replayed_and_rollback_keeps_owner(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "corrupt.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "corrupt-checkpoint"
    await _seed(sessions, run_id)
    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None
        row.checksum = "0" * 64
        await session.commit()

    async with sessions() as session:
        projection, tail, position = await GraphEventStore(session).load_projection_with_tail(
            run_id, persist_checkpoint=False
        )
        assert position == 1
        assert [item.event_id for item in tail] == ["event-first"]
        assert node_states_view(projection) == {"first": "planned"}
        assert await session.get(GraphProjectionCheckpointModel, run_id) is None
        await session.rollback()

    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None and row.checksum == "0" * 64
    await engine.dispose()


async def test_dirty_checkpoint_is_not_overwritten_when_autoflush_is_disabled(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "dirty.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "dirty-checkpoint"
    await _seed(sessions, run_id)
    try:
        async with sessions() as session:
            row = await session.get(GraphProjectionCheckpointModel, run_id)
            assert row is not None
            row.checksum = "0" * 64
            with session.no_autoflush:
                projection, tail, position = await GraphEventStore(
                    session
                ).load_projection_with_tail(run_id, persist_checkpoint=False)
            assert position == 1
            assert [item.event_id for item in tail] == ["event-first"]
            assert node_states_view(projection) == {"first": "planned"}
            await session.rollback()
        async with sessions() as session:
            row = await session.get(GraphProjectionCheckpointModel, run_id)
            assert row is not None and row.checksum != "0" * 64
    finally:
        await engine.dispose()


async def test_in_place_checkpoint_json_edit_is_not_overwritten(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "nested-dirty.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "nested-dirty-checkpoint"
    await _seed(sessions, run_id)
    try:
        async with sessions() as session:
            row = await session.get(GraphProjectionCheckpointModel, run_id)
            assert row is not None
            row.envelope["checksum"] = "0" * 64
            assert row not in session.dirty
            projection, tail, position = await GraphEventStore(session).load_projection_with_tail(
                run_id, persist_checkpoint=False
            )
            assert position == 1
            assert [item.event_id for item in tail] == ["event-first"]
            assert node_states_view(projection) == {"first": "planned"}
            await session.rollback()
        async with sessions() as session:
            row = await session.get(GraphProjectionCheckpointModel, run_id)
            assert row is not None and row.envelope["checksum"] != "0" * 64
    finally:
        await engine.dispose()


async def test_stale_checkpoint_replays_only_its_durable_tail(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "stale.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "stale-checkpoint"
    await _seed(sessions, run_id)
    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None
        old = (
            row.position,
            row.projection_schema_version,
            row.terminal,
            row.checksum,
            deepcopy(row.envelope),
        )
        await GraphEventStore(session).append_events(run_id, 1, [_node(run_id, "second")])
        await session.commit()
    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None
        (row.position, row.projection_schema_version, row.terminal, row.checksum, row.envelope) = (
            old
        )
        await session.commit()
    try:
        async with sessions() as session:
            projection, tail, position = await GraphEventStore(session).load_projection_with_tail(
                run_id, persist_checkpoint=False
            )
        assert position == 2
        assert [item.event_id for item in tail] == ["event-second"]
        assert node_states_view(projection) == {"first": "planned", "second": "planned"}
    finally:
        await engine.dispose()


async def test_checkpoint_ahead_of_authority_is_unavailable(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "ahead.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "ahead-checkpoint"
    await _seed(sessions, run_id)
    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None
        row.position = 2
        await session.commit()
    try:
        async with sessions() as session:
            with pytest.raises(GraphReadModelUnavailable, match="history_incomplete"):
                await GraphEventStore(session).load_projection_with_tail(run_id)
    finally:
        await engine.dispose()


async def test_incomplete_history_takes_precedence_over_malformed_checkpoint_json(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "ahead-malformed.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "ahead-malformed-checkpoint"
    await _seed(sessions, run_id)
    async with sessions() as session:
        await session.execute(
            text(
                "UPDATE graph_projection_checkpoints SET position = 2, envelope = :bad "
                "WHERE run_id = :run_id"
            ),
            {"bad": "{not valid JSON", "run_id": run_id},
        )
        await session.commit()
    try:
        async with sessions() as session:
            with pytest.raises(GraphReadModelUnavailable, match="history_incomplete"):
                await GraphEventStore(session).load_projection_with_tail(run_id)
    finally:
        await engine.dispose()


async def test_history_error_uses_original_snapshot_if_checkpoint_is_repaired_concurrently(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ahead-repaired.db"
    engine = create_engine(db_path)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "ahead-repaired-checkpoint"
    await _seed(sessions, run_id)
    async with sessions() as session:
        row = await session.get(GraphProjectionCheckpointModel, run_id)
        assert row is not None
        valid_envelope = json.dumps(row.envelope)
        await session.execute(
            text(
                "UPDATE graph_projection_checkpoints SET position = 2, envelope = :bad "
                "WHERE run_id = :run_id"
            ),
            {"bad": "{not valid JSON", "run_id": run_id},
        )
        await session.commit()

    repaired = False

    def repair_after_authority_query(
        _conn: object, _cursor: object, statement: str, *_rest: object
    ) -> None:
        nonlocal repaired
        lowered = statement.lower()
        if not repaired and all(part in lowered for part in ("count(", "events_v2", "version")):
            repaired = True
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "UPDATE graph_projection_checkpoints SET position = 1, envelope = ? "
                    "WHERE run_id = ?",
                    (valid_envelope, run_id),
                )
                connection.commit()

    event.listen(engine.sync_engine, "after_cursor_execute", repair_after_authority_query)
    try:
        async with sessions() as session:
            with pytest.raises(GraphReadModelUnavailable, match="history_incomplete"):
                await GraphEventStore(session).load_projection_with_tail(run_id)
        assert repaired
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", repair_after_authority_query)
        await engine.dispose()


async def test_zero_head_finalization_integrity_precedes_malformed_checkpoint_json(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "zero-head-malformed.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "zero-head-malformed-checkpoint"
    async with sessions() as session:
        await session.execute(
            text(
                "INSERT INTO graph_projection_checkpoints "
                "(run_id, position, projection_schema_version, terminal, checksum, envelope) "
                "VALUES (:run_id, 0, :schema_version, 0, :checksum, :bad)"
            ),
            {
                "run_id": run_id,
                "schema_version": PROJECTION_SCHEMA_VERSION,
                "checksum": "0" * 64,
                "bad": "{not valid JSON",
            },
        )
        await session.execute(
            text(
                "INSERT INTO events_v2 (aggregate_id, version, event_type, payload, timestamp) "
                "VALUES (:run_id, 1, 'run_worktree_commit_completed', :payload, :timestamp)"
            ),
            {
                "run_id": run_id,
                "payload": json.dumps(
                    {"commit_type": "graph_run_finalization", "accepted_tree_sha": "a" * 40}
                ),
                "timestamp": "2026-01-01T00:00:00+00:00",
            },
        )
        await session.commit()
    try:
        async with sessions() as session:
            with pytest.raises(GraphReadModelUnavailable, match="history_incomplete"):
                await GraphEventStore(session).load_projection_with_tail(run_id)
    finally:
        await engine.dispose()
