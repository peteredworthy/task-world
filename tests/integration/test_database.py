"""Integration tests for database setup and ORM models."""

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.engine import AdaptedConnection, ExceptionContext
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import Base, create_engine, create_session_factory, init_db
from orchestrator.db import (
    EventV2Model,
    GraphProjectionCheckpointModel,
    RunModel,
)
from orchestrator.db.models import (
    GraphProjectionCheckpointModel as CompatibilityGraphProjectionCheckpointModel,
)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


def _make_run(run_id: str = "run-1", repo_name: str = "proj-1") -> RunModel:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return RunModel(
        id=run_id,
        repo_name=repo_name,
        status="draft",
        runner_config={},
        config={},
        created_at=now,
        updated_at=now,
    )


async def test_engine_creation() -> None:
    engine = create_engine(":memory:")
    assert engine is not None
    await engine.dispose()


async def test_init_db_creates_tables() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    async with engine.begin() as conn:
        tables = await conn.run_sync(lambda sync_conn: sync_conn.dialect.get_table_names(sync_conn))
    assert "runs" in tables
    assert "steps" not in tables
    assert "tasks" not in tables
    assert "attempts" not in tables
    assert "events_v2" in tables
    await engine.dispose()


@pytest.mark.graph_qualification
async def test_cancelled_sqlite_read_releases_its_write_transaction(tmp_path: Path) -> None:
    """Recovery can write while it still handles the cancelled reader's exception."""
    engine = create_engine(tmp_path / "cancelled-read.db")
    sessions = create_session_factory(engine)
    loop = asyncio.get_running_loop()
    query_started = asyncio.Event()
    cancellation_observed = asyncio.Event()
    release_query = Event()
    statement = "SELECT hold_read() UNION ALL SELECT 2"

    def hold_read() -> int:
        loop.call_soon_threadsafe(query_started.set)
        assert release_query.wait(5)
        return 1

    def register_read(dbapi_connection: AdaptedConnection, _record: object) -> None:
        dbapi_connection.run_async(
            lambda connection: connection.create_function("hold_read", 0, hold_read)
        )

    def observe_cancellation(context: ExceptionContext) -> None:
        if context.statement == statement and isinstance(
            context.original_exception, asyncio.CancelledError
        ):
            cancellation_observed.set()

    event.listen(engine.sync_engine, "connect", register_read)
    event.listen(engine.sync_engine, "handle_error", observe_cancellation)
    await init_db(engine)

    async def read_then_recover() -> None:
        try:
            async with sessions() as writer:
                await writer.execute(text("BEGIN IMMEDIATE"))
                await writer.execute(text(statement))
        except asyncio.CancelledError:
            async with sessions() as recovery:
                await recovery.execute(text("PRAGMA busy_timeout=100"))
                await recovery.execute(text("BEGIN IMMEDIATE"))
                await recovery.rollback()
            raise

    task = asyncio.create_task(read_then_recover())
    try:
        await asyncio.wait_for(query_started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(cancellation_observed.wait(), 5)
        release_query.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 5)
    finally:
        release_query.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_crud_run(session: AsyncSession) -> None:
    run = _make_run()
    session.add(run)
    await session.flush()

    result = await session.execute(select(RunModel).where(RunModel.id == "run-1"))
    loaded = result.scalar_one()
    assert loaded.repo_name == "proj-1"
    assert loaded.status == "draft"


async def test_event_v2_insert_and_query(session: AsyncSession) -> None:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc).isoformat()
    events = [
        EventV2Model(
            aggregate_id="run-1",
            event_type="run_metadata_updated",
            timestamp=now,
            payload=json.dumps({"old_status": "draft", "new_status": "active"}),
            version=1,
        ),
        EventV2Model(
            aggregate_id="run-1",
            event_type="agent_output",
            timestamp=now,
            payload=json.dumps(
                {"task_id": "t1", "old_status": "pending", "new_status": "building"}
            ),
            version=2,
        ),
    ]
    session.add_all(events)
    await session.flush()

    result = await session.execute(
        select(EventV2Model)
        .where(EventV2Model.aggregate_id == "run-1")
        .order_by(EventV2Model.position)
    )
    loaded = result.scalars().all()
    assert len(loaded) == 2
    assert loaded[0].event_type == "run_metadata_updated"
    assert loaded[1].event_type == "agent_output"


def test_event_v2_metadata_exposes_durability_contract() -> None:
    table = EventV2Model.__table__

    assert table.primary_key.columns.keys() == ["position"]
    assert table.c.position.autoincrement is True

    required_columns = {
        "position",
        "aggregate_id",
        "event_type",
        "payload",
        "timestamp",
        "version",
    }
    assert required_columns <= set(table.columns.keys())
    for column_name in required_columns:
        assert not table.c[column_name].nullable
    assert "event_id" not in table.columns
    assert "import_id" not in table.columns

    unique_constraints = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if constraint.name
    }
    assert unique_constraints["uq_events_v2_aggregate_version"] == ("aggregate_id", "version")

    indexes = {
        index.name: tuple(column.name for column in index.columns) for index in table.indexes
    }
    assert indexes["idx_events_v2_aggregate"] == ("aggregate_id", "position")
    assert indexes["idx_events_v2_type"] == ("event_type", "position")


async def test_file_database_current_schema_and_retry_identity(tmp_path: Path) -> None:
    db_path = tmp_path / "events-v2-current-schema.sqlite"
    engine = create_engine(db_path)
    await init_db(engine)
    factory = create_session_factory(engine)

    async with engine.begin() as conn:
        schema = await conn.run_sync(
            lambda sync_conn: {
                "columns": {
                    column["name"]: column for column in inspect(sync_conn).get_columns("events_v2")
                },
                "pk": inspect(sync_conn).get_pk_constraint("events_v2"),
                "unique": inspect(sync_conn).get_unique_constraints("events_v2"),
                "indexes": inspect(sync_conn).get_indexes("events_v2"),
            }
        )

    assert set(schema["columns"]) >= {
        "position",
        "aggregate_id",
        "event_type",
        "payload",
        "timestamp",
        "version",
    }
    assert schema["pk"]["constrained_columns"] == ["position"]
    assert any(
        constraint["name"] == "uq_events_v2_aggregate_version"
        and constraint["column_names"] == ["aggregate_id", "version"]
        for constraint in schema["unique"]
    )
    indexes = {index["name"]: index["column_names"] for index in schema["indexes"]}
    assert indexes["idx_events_v2_aggregate"] == ["aggregate_id", "position"]
    assert indexes["idx_events_v2_type"] == ["event_type", "position"]

    async with factory() as current_session:
        await current_session.execute(
            text(
                "INSERT INTO events_v2"
                " (aggregate_id, event_type, payload, timestamp, version)"
                " VALUES (:aggregate_id, :event_type, :payload, :timestamp, :version)"
            ),
            {
                "aggregate_id": "retry-run",
                "event_type": "run_metadata_updated",
                "payload": json.dumps({"run_id": "retry-run"}),
                "timestamp": "2025-01-15T10:30:00Z",
                "version": 1,
            },
        )
        await current_session.flush()
        await current_session.commit()

        with pytest.raises(IntegrityError):
            await current_session.execute(
                text(
                    "INSERT INTO events_v2"
                    " (aggregate_id, event_type, payload, timestamp, version)"
                    " VALUES (:aggregate_id, :event_type, :payload, :timestamp, :version)"
                ),
                {
                    "aggregate_id": "retry-run",
                    "event_type": "agent_output",
                    "payload": json.dumps({"run_id": "retry-run", "task_id": "task-1"}),
                    "timestamp": "2025-01-15T10:30:01Z",
                    "version": 1,
                },
            )
            await current_session.flush()

        await current_session.rollback()

    async with factory() as verify_session:
        count = await verify_session.scalar(
            text(
                "SELECT COUNT(*) FROM events_v2"
                " WHERE aggregate_id = :aggregate_id AND version = :version"
            ),
            {"aggregate_id": "retry-run", "version": 1},
        )
        assert count == 1

    await engine.dispose()


async def test_file_database_is_created_directly_from_current_metadata(tmp_path: Path) -> None:
    db_path = tmp_path / "current-schema.sqlite"
    engine = create_engine(db_path)
    await init_db(engine)

    async with engine.begin() as conn:
        schema = await conn.run_sync(
            lambda sync_conn: {
                "tables": set(inspect(sync_conn).get_table_names()),
                "archival_columns": {
                    column["name"]
                    for column in inspect(sync_conn).get_columns("graph_archival_view_checkpoints")
                },
                "fact_columns": {
                    column["name"]
                    for column in inspect(sync_conn).get_columns(
                        "graph_node_detail_collection_facts"
                    )
                },
                "graph_checkpoint_columns": {
                    column["name"]
                    for column in inspect(sync_conn).get_columns("graph_projection_checkpoints")
                },
                "blocker_indexes": {
                    index["name"]
                    for index in inspect(sync_conn).get_indexes("graph_final_blocker_view_entries")
                },
            }
        )

    assert schema["tables"] == set(Base.metadata.tables)
    assert "alembic_version" not in schema["tables"]
    assert schema["archival_columns"] == {"run_id", "position", "target_position"}
    assert schema["fact_columns"] == {
        "run_id",
        "node_id",
        "collection_name",
        "item_key",
        "position",
        "payload_json",
        "payload_bytes",
    }
    assert schema["graph_checkpoint_columns"] == {
        "run_id",
        "position",
        "projection_schema_version",
        "terminal",
        "checksum",
        "envelope",
    }
    assert GraphProjectionCheckpointModel.__tablename__ == "graph_projection_checkpoints"
    assert CompatibilityGraphProjectionCheckpointModel is GraphProjectionCheckpointModel
    assert "idx_graph_final_blocker_view_entries_run_region_sequence" in schema["blocker_indexes"]

    factory = create_session_factory(engine)
    async with factory() as session:
        session.add(_make_run(run_id="preserved-run"))
        await session.commit()

    await init_db(engine)
    async with factory() as session:
        assert (
            await session.scalar(select(RunModel.id).where(RunModel.id == "preserved-run"))
            == "preserved-run"
        )

    await engine.dispose()


async def test_events_v2_retry_identity_is_aggregate_version_not_payload_identity(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "events-v2-identity-limitation.sqlite"
    engine = create_engine(db_path)
    await init_db(engine)
    factory = create_session_factory(engine)

    payload = json.dumps({"run_id": "retry-run", "status": "active"})
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO events_v2"
                " (aggregate_id, event_type, payload, timestamp, version)"
                " VALUES (:aggregate_id, :event_type, :payload, :timestamp, :version)"
            ),
            {
                "aggregate_id": "retry-run",
                "event_type": "run_metadata_updated",
                "payload": payload,
                "timestamp": "2025-01-15T10:30:00Z",
                "version": 1,
            },
        )
        await session.execute(
            text(
                "INSERT INTO events_v2"
                " (aggregate_id, event_type, payload, timestamp, version)"
                " VALUES (:aggregate_id, :event_type, :payload, :timestamp, :version)"
            ),
            {
                "aggregate_id": "retry-run",
                "event_type": "run_metadata_updated",
                "payload": payload,
                "timestamp": "2025-01-15T10:30:00Z",
                "version": 2,
            },
        )
        await session.commit()

    async with factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "INSERT INTO events_v2"
                    " (aggregate_id, event_type, payload, timestamp, version)"
                    " VALUES (:aggregate_id, :event_type, :payload, :timestamp, :version)"
                ),
                {
                    "aggregate_id": "retry-run",
                    "event_type": "agent_output",
                    "payload": json.dumps({"run_id": "retry-run", "task_id": "task-1"}),
                    "timestamp": "2025-01-15T10:30:01Z",
                    "version": 2,
                },
            )
            await session.flush()

        await session.rollback()

    async with factory() as verify_session:
        rows = (
            (
                await verify_session.execute(
                    text(
                        "SELECT position, payload, version FROM events_v2"
                        " WHERE aggregate_id = :aggregate_id ORDER BY position"
                    ),
                    {"aggregate_id": "retry-run"},
                )
            )
            .mappings()
            .all()
        )

    assert [(row["version"], row["payload"]) for row in rows] == [(1, payload), (2, payload)]
    await engine.dispose()


async def test_run_fields_roundtrip(session: AsyncSession) -> None:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    run = RunModel(
        id="run-full",
        repo_name="proj-1",
        source_branch="main",
        status="active",
        routine_id="routine-1",
        routine_sha="abc123",
        routine_source="local",
        runner_type="openhands_local",
        runner_config={"key": "val"},
        worktree_enabled=True,
        worktree_path="/tmp/wt",
        delete_worktree_on_completion=False,
        config={"feature": "auth"},
        created_at=now,
        updated_at=now,
        started_at=now,
        total_duration_ms=30000,
    )
    session.add(run)
    await session.flush()

    result = await session.execute(select(RunModel).where(RunModel.id == "run-full"))
    loaded = result.scalar_one()
    assert loaded.routine_id == "routine-1"
    assert loaded.routine_sha == "abc123"
    assert loaded.runner_type == "openhands_local"
    assert loaded.runner_config == {"key": "val"}
    assert loaded.worktree_enabled is True
    assert loaded.worktree_path == "/tmp/wt"
    assert loaded.config == {"feature": "auth"}
