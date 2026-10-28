"""Supported graph storage refuses incompatible inputs before operational writes."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text, update

from orchestrator.db import (
    ProjectionRegistry,
    RunModel,
    RunStateProjector,
    bootstrap_from_jsonl,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import RunCreated


_TIMESTAMP = "2026-10-27T10:00:00Z"


def _record(position: int, run_id: str, **fields: object) -> dict[str, object]:
    return {
        "format_version": 1,
        "position": position,
        "aggregate_id": run_id,
        "event_type": "run_created",
        "timestamp": _TIMESTAMP,
        "payload": {
            "run_id": run_id,
            "event_type": "run_created",
            "timestamp": _TIMESTAMP,
            "repo_name": "supported-graph",
            **fields,
        },
    }


async def test_unmarked_database_is_refused_before_schema_creation(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "unsupported.db")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE historical_runs (id TEXT)"))
        with pytest.raises(ValueError, match="(?i)(unsupported|format)"):
            await init_db(engine)
        async with engine.connect() as connection:
            tables = (
                (
                    await connection.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table'")
                    )
                )
                .scalars()
                .all()
            )
        assert tables == ["historical_runs"]
    finally:
        await engine.dispose()


async def test_current_database_has_explicit_format_marker(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "supported.db")
    try:
        await init_db(engine)
        await init_db(engine)
        async with engine.connect() as connection:
            assert (await connection.execute(text("PRAGMA user_version"))).scalar_one() == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "removed",
    [
        {"execution_mode": "legacy"},
        {"execution_mode": "graph"},
        {"run_snapshot": {"status": "completed"}},
    ],
)
def test_run_created_refuses_removed_compatibility_fields(removed: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RunCreated.model_validate({"run_id": "r", **removed})


@pytest.mark.parametrize(
    "unsupported",
    [
        {"execution_mode": "legacy"},
        {"run_snapshot": {"execution_mode": "legacy", "status": "completed"}},
        {
            "routine_embedded": {
                "id": "legacy-routine",
                "name": "Legacy",
                "execution_mode": "legacy",
                "steps": [],
            }
        },
        {"routine_embedded": {"id": "invalid-routine", "name": "Invalid", "steps": "bad"}},
        {"routine_source": "historical"},
        {"runner_type": "unsupported"},
        {"merge_strategy": "replace"},
        {"env_file_specs": [{"promote_on_success": True}]},
        {"token_usage_by_model": [{"model": "model", "cost_usd": -1}]},
        {"config": {"max_planner_executions_per_node": 0}},
        {"config": {"graph_execution_budget": {"max_runner_starts": True}}},
    ],
)
async def test_segmented_import_rejects_wrapped_legacy_without_partial_state(
    tmp_path: Path, unsupported: dict[str, object]
) -> None:
    journal = tmp_path / "history.jsonl"
    (tmp_path / "history.1-1.jsonl").write_text(json.dumps(_record(1, "graph-draft")) + "\n")
    journal.write_text(json.dumps(_record(2, "legacy", **unsupported)) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            registry = ProjectionRegistry()
            registry.register(RunStateProjector())
            with pytest.raises(ValueError, match="(?i)(unsupported|invalid|legacy|format)"):
                await bootstrap_from_jsonl(session, journal, registry)
            # The caller may catch the error and commit. Refusal must remain atomic.
            await session.commit()
            assert (await session.execute(text("SELECT COUNT(*) FROM events_v2"))).scalar_one() == 0
            assert (await session.execute(text("SELECT COUNT(*) FROM runs"))).scalar_one() == 0
    finally:
        await engine.dispose()


async def test_current_graph_creation_preserves_unconstrained_routine_inputs(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "history.jsonl"
    journal.write_text(
        json.dumps(
            _record(
                1,
                "current-graph",
                config={"interaction_contract": "legacy"},
                routine_embedded={
                    "id": "graph-routine",
                    "name": "Graph",
                    "execution_mode": "graph",
                    "steps": [],
                },
            )
        )
        + "\n"
    )
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            registry = ProjectionRegistry()
            registry.register(RunStateProjector())
            await bootstrap_from_jsonl(session, journal, registry)
            await session.commit()
            config = await session.scalar(text("SELECT config FROM runs"))
            assert json.loads(config)["interaction_contract"] == "legacy"
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 1
        await init_db(engine)
    finally:
        await engine.dispose()


async def test_marked_database_refuses_nested_legacy_creation_on_reopen(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "marked.db")
    try:
        await init_db(engine)
        payload = _record(
            1,
            "nested-legacy",
            routine_embedded={
                "id": "legacy-routine",
                "name": "Legacy",
                "execution_mode": "legacy",
                "steps": [],
            },
        )["payload"]
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO events_v2 (aggregate_id, event_type, payload, timestamp, version) "
                    "VALUES ('nested-legacy', 'run_created', :payload, :timestamp, 1)"
                ),
                {"payload": json.dumps(payload), "timestamp": _TIMESTAMP},
            )
        with pytest.raises(ValueError, match="(?i)(unsupported|legacy|graph)"):
            await init_db(engine)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT COUNT(*) FROM events_v2")) == 1
            assert await connection.scalar(text("SELECT COUNT(*) FROM runs")) == 0
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    ("field", "unsupported"),
    [
        ("status", "completed"),
        ("routine_source", "historical"),
        ("runner_type", "unsupported"),
        ("merge_strategy", "replace"),
        ("env_file_specs", [{"promote_on_success": True}]),
        ("token_usage_by_model", [{"model": "model", "cost_usd": -1}]),
        ("config", {"max_planner_executions_per_node": 0}),
        ("config", {"graph_execution_budget": {"max_runner_starts": True}}),
    ],
)
async def test_marked_database_refuses_unsupported_materialized_creation_fields(
    tmp_path: Path, field: str, unsupported: object
) -> None:
    from orchestrator.db import UnsupportedPersistenceFormatError, create_wired_event_store_v2

    engine = create_engine(tmp_path / "marked.db")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(
                RunCreated(run_id="current")
            )
            await session.commit()
            await session.execute(
                update(RunModel).where(RunModel.id == "current").values({field: unsupported})
            )
            await session.commit()
        with pytest.raises(UnsupportedPersistenceFormatError, match="materialized run metadata"):
            await init_db(engine)
        async with create_session_factory(engine)() as session:
            assert await session.scalar(select(getattr(RunModel, field))) == unsupported
    finally:
        await engine.dispose()


async def test_unknown_journal_format_is_refused(tmp_path: Path) -> None:
    journal = tmp_path / "history.jsonl"
    record = _record(1, "graph-draft")
    del record["format_version"]
    journal.write_text(json.dumps(record) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            with pytest.raises(ValueError, match="(?i)(unsupported|format)"):
                await bootstrap_from_jsonl(session, journal, ProjectionRegistry())
    finally:
        await engine.dispose()


async def test_marked_database_refuses_legacy_event_on_reopen(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "marked.db")
    try:
        await init_db(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO events_v2 (aggregate_id, event_type, payload, timestamp, version) "
                    "VALUES ('r', 'task_created', '{}', :timestamp, 1)"
                ),
                {"timestamp": _TIMESTAMP},
            )
        with pytest.raises(ValueError, match="(?i)(unsupported|unknown)"):
            await init_db(engine)
    finally:
        await engine.dispose()


async def test_current_envelope_cannot_append_removed_workflow_event() -> None:
    from orchestrator.db import SqliteEventStore
    from orchestrator.workflow import WorkflowEvent

    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            store = SqliteEventStore(session)
            with pytest.raises(ValueError, match="(?i)(unsupported|unknown)"):
                await store.append(
                    [
                        RunCreated(run_id="draft"),
                        WorkflowEvent(run_id="draft", event_type="task_created"),
                    ]
                )
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 0
    finally:
        await engine.dispose()


async def test_projection_failure_rolls_back_import_even_when_caller_commits(
    tmp_path: Path,
) -> None:
    class FailedProjectionError(ValueError):
        pass

    class RefusingProjector(RunStateProjector):
        async def handle(self, event, session):
            await super().handle(event, session)
            raise FailedProjectionError("projection cannot accept record")

    journal = tmp_path / "history.jsonl"
    journal.write_text(json.dumps(_record(1, "draft")) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            registry = ProjectionRegistry()
            registry.register(RefusingProjector())
            with pytest.raises(FailedProjectionError):
                await bootstrap_from_jsonl(session, journal, registry)
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 0
            assert await session.scalar(text("SELECT COUNT(*) FROM runs")) == 0
            assert await session.scalar(text("SELECT COUNT(*) FROM projection_checkpoints")) == 0
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "record_mutation",
    [
        {"event_type": "task_created"},
        {"format_version": 2},
        {"position": True},
        {"payload": {"run_id": "other", "event_type": "run_created", "timestamp": _TIMESTAMP}},
        {
            "payload": {
                "run_id": "draft",
                "event_type": "run_created",
                "timestamp": _TIMESTAMP,
                "status": "completed",
            }
        },
    ],
)
async def test_current_journal_refuses_unknown_invalid_or_legacy_records(
    tmp_path: Path, record_mutation: dict[str, object]
) -> None:
    journal = tmp_path / "history.jsonl"
    journal.write_text(json.dumps({**_record(1, "draft"), **record_mutation}) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            with pytest.raises(ValueError):
                await bootstrap_from_jsonl(session, journal, ProjectionRegistry())
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 0
    finally:
        await engine.dispose()


async def test_conflicting_segment_positions_refused_before_import(tmp_path: Path) -> None:
    journal = tmp_path / "history.jsonl"
    (tmp_path / "history.1-1.jsonl").write_text(json.dumps(_record(1, "one")) + "\n")
    journal.write_text(json.dumps(_record(1, "other")) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            with pytest.raises(ValueError, match="Conflicting journal"):
                await bootstrap_from_jsonl(session, journal, ProjectionRegistry())
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 0
    finally:
        await engine.dispose()


async def test_existing_sql_does_not_hide_unsupported_recovery_inputs(tmp_path: Path) -> None:
    from orchestrator.db import create_wired_event_store_v2

    journal = tmp_path / "history.jsonl"
    journal.write_text(json.dumps(_record(2, "legacy", execution_mode="legacy")) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(
                RunCreated(run_id="supported")
            )
            await session.commit()
            with pytest.raises(ValueError):
                await bootstrap_from_jsonl(session, journal, ProjectionRegistry())
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 1
            assert await session.scalar(text("SELECT id FROM runs")) == "supported"
    finally:
        await engine.dispose()


async def test_validation_only_checks_journals_without_bootstrapping(tmp_path: Path) -> None:
    journal = tmp_path / "history.jsonl"
    journal.write_text(json.dumps(_record(1, "draft")) + "\n")
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            await bootstrap_from_jsonl(session, journal, ProjectionRegistry(), validate_only=True)
            await session.commit()
            assert await session.scalar(text("SELECT COUNT(*) FROM events_v2")) == 0
            assert await session.scalar(text("SELECT COUNT(*) FROM runs")) == 0
    finally:
        await engine.dispose()


def test_graph_clarification_envelope_uses_graph_payload_contract() -> None:
    from orchestrator.db import validate_stored_event
    from orchestrator.graph import EventEnvelope

    envelope = EventEnvelope.model_validate(
        {
            "event_id": "clarification-event",
            "run_id": "r",
            "position": 1,
            "event_type": "clarification_requested",
            "schema_version": 1,
            "actor": {"kind": "controller"},
            "timestamp": _TIMESTAMP,
            "payload": {
                "request_id": "request",
                "node_id": "node",
                "task_id": "task",
                "execution_id": "execution",
                "attempt_num": 1,
                "questions": [],
            },
        }
    )
    assert (
        validate_stored_event(
            aggregate_id="graph:r",
            event_type=envelope.event_type,
            payload=envelope.model_dump_json(),
            timestamp=_TIMESTAMP,
        )
        is None
    )
    with pytest.raises(ValueError, match="(?i)(unknown|unsupported)"):
        validate_stored_event(
            aggregate_id="r",
            event_type="clarification_requested",
            payload=envelope.model_dump_json(),
            timestamp=_TIMESTAMP,
        )
