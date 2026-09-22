from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import (
    EventV2Model,
    GraphArtifactReferenceModel,
    GraphEventSummaryModel,
    GraphNodeDetailCollectionFactModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
    RunModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope, GraphProjection, StoredArtifactRef
from orchestrator.graph_runtime import GraphEventStore, GraphMaintainedReadModelWriter
from orchestrator.graph_runtime.store import graph_aggregate_id
from tests.unit.graph_test_utils import canonical_event_payload


@pytest.fixture
async def database(
    tmp_path: Path,
) -> AsyncGenerator[tuple[async_sessionmaker[AsyncSession], Path], None]:
    db_path = tmp_path / "graph.db"
    engine = create_engine(db_path)
    await init_db(engine)
    yield create_session_factory(engine), db_path
    await engine.dispose()


def _event(
    event_id: str,
    run_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        run_id=run_id,
        position=-1,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        causation_id="test",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(event_type, payload),
    )


def _events_with_artifact(run_id: str) -> list[EventEnvelope]:
    content_hash = "sha256:" + ("a" * 64)
    reference = StoredArtifactRef(
        artifact_id=content_hash,
        content_hash=content_hash,
        size_bytes=3,
        media_type="text/plain",
        encoding="utf-8",
        storage_uri=f"artifact://sha256/{'a' * 64}",
    )
    return [
        _event(
            "node-created",
            run_id,
            "node_created",
            {"node_id": "check-node", "kind": "check", "state": "planned"},
        ),
        _event(
            "check-result",
            run_id,
            "output_record_accepted",
            {
                "record_id": "check-1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-node",
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "attempt_number": 1,
                "value": {
                    "status": "passed",
                    "classification": "passed",
                    "command_id": "check-command",
                    "command_text": "true",
                    "command": {"id": "check-command", "cmd": "true", "timeout_seconds": 1},
                    "worktree_path": "/tmp/worktree",
                    "base_snapshot_id": "snapshot-1",
                    "execution_id": "execution-1",
                    "duration_ms": 1,
                    "stdout_tail": "tail",
                    "stdout_ref": reference.model_dump(mode="json"),
                    "stderr_tail": "",
                    "stderr_ref": None,
                    "stdout_truncated": True,
                    "stderr_truncated": False,
                    "timeout_seconds": 1,
                    "environment_policy": {"cwd": "/tmp/worktree", "env": "inherited"},
                },
            },
        ),
    ]


def _events_with_usage(run_id: str) -> list[EventEnvelope]:
    return [
        *_events_with_artifact(run_id),
        _event(
            "node-usage",
            run_id,
            "node_usage_recorded",
            {
                "node_id": "check-node",
                "node_kind": "check",
                "node_role": "verifier",
                "execution_id": "usage-execution",
                "usage_index": 0,
                "usage_count": 1,
                "usage_key": "usage-execution:0",
                "model": "test-model",
                "gen_ai_usage_input_tokens": 17,
                "gen_ai_usage_output_tokens": 9,
                "latency_ms": 26,
                "num_actions": 2,
            },
        ),
    ]


class WriterMaintenanceDelegator:
    """Real transaction-scoped writer decorator base for rollback tests."""

    def __init__(self, session: AsyncSession) -> None:
        self._delegate = GraphMaintainedReadModelWriter(session)

    async def append_run_usage_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        run_model: RunModel | None = None,
    ) -> None:
        await self._delegate.append_run_usage_events(run_id, events, run_model=run_model)

    async def reset_run_usage_read_model(self, run_id: str) -> None:
        await self._delegate.reset_run_usage_read_model(run_id)

    async def rebuild_archival_views(self, run_id: str, *, batch_size: int) -> bool:
        return await self._delegate.rebuild_archival_views(run_id, batch_size=batch_size)

    async def persist_projection_snapshot(
        self,
        run_id: str,
        projection: GraphProjection,
        position: int,
        *,
        previous_position: int | None = None,
        archival_views_unchanged: bool = False,
    ) -> GraphProjectionSnapshotModel:
        return await self._delegate.persist_projection_snapshot(
            run_id,
            projection,
            position,
            previous_position=previous_position,
            archival_views_unchanged=archival_views_unchanged,
        )


class FailAfterArtifactReferenceWriter(WriterMaintenanceDelegator):
    """Real writer decorator that fails after staging reference rows."""

    def __init__(self, session: AsyncSession) -> None:
        self._delegate = GraphMaintainedReadModelWriter(session)

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_event_summaries(run_id, events)

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_artifact_references(run_id, events)
        raise RuntimeError("injected maintained-writer failure")

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.append_node_detail_summaries(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
        )

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.advance_projection_snapshot(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )


class FailAfterNodeDetailWriter(WriterMaintenanceDelegator):
    """Real writer decorator that fails after node-detail facts are staged."""

    def __init__(self, session: AsyncSession) -> None:
        self._delegate = GraphMaintainedReadModelWriter(session)

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_event_summaries(run_id, events)

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_artifact_references(run_id, events)

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.append_node_detail_summaries(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
        )
        raise RuntimeError("injected node-detail writer failure")

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.advance_projection_snapshot(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )


class FailAfterProjectionSnapshotWriter(WriterMaintenanceDelegator):
    """Real writer decorator that fails after checkpoint rows are staged."""

    def __init__(self, session: AsyncSession) -> None:
        self._delegate = GraphMaintainedReadModelWriter(session)

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_event_summaries(run_id, events)

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_artifact_references(run_id, events)

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.append_node_detail_summaries(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
        )

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.advance_projection_snapshot(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )
        raise RuntimeError("injected projection snapshot writer failure")


class FailAfterUsageWriter(WriterMaintenanceDelegator):
    """Real writer decorator that fails after usage read fields are staged."""

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_event_summaries(run_id, events)

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        await self._delegate.append_artifact_references(run_id, events)

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.append_node_detail_summaries(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
        )

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        await self._delegate.advance_projection_snapshot(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )

    async def append_run_usage_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        run_model: RunModel | None = None,
    ) -> None:
        await super().append_run_usage_events(run_id, events, run_model=run_model)
        raise RuntimeError("injected usage writer failure")


@pytest.mark.asyncio
async def test_writer_stages_both_families_without_owning_commit(
    database: tuple[async_sessionmaker[AsyncSession], Path],
) -> None:
    run_id = "writer-transaction"
    events = _events_with_artifact(run_id)
    session_factory, _ = database

    async with session_factory() as session:
        async with session.begin():
            await GraphEventStore(session).append_events(run_id, 0, events)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(GraphEventSummaryModel)
                    .where(GraphEventSummaryModel.run_id == run_id)
                )
                == 2
            )
            assert await session.get(GraphArtifactReferenceModel, (run_id, "sha256:" + "a" * 64))

            async with session_factory() as fresh_session:
                assert (
                    await fresh_session.scalar(
                        select(func.count())
                        .select_from(EventV2Model)
                        .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                    )
                    == 0
                )

        async with session_factory() as committed_session:
            assert (
                await committed_session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                )
                == 2
            )


@pytest.mark.asyncio
async def test_maintained_writer_failure_rolls_back_events_outbox_and_derived_rows(
    database: tuple[async_sessionmaker[AsyncSession], Path],
) -> None:
    run_id = "writer-rollback"
    events = _events_with_artifact(run_id)
    session_factory, db_path = database

    with pytest.raises(RuntimeError, match="injected maintained-writer failure"):
        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(
                    session,
                    maintained_read_model_writer=FailAfterArtifactReferenceWriter(session),
                ).append_events(run_id, 0, events)

    async with session_factory() as fresh_session:
        assert (
            await fresh_session.scalar(
                select(func.count())
                .select_from(EventV2Model)
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
            == 0
        )
        assert (
            await fresh_session.scalar(
                select(func.count())
                .select_from(GraphEventSummaryModel)
                .where(GraphEventSummaryModel.run_id == run_id)
            )
            == 0
        )
        assert (
            await fresh_session.scalar(
                select(func.count())
                .select_from(GraphArtifactReferenceModel)
                .where(GraphArtifactReferenceModel.run_id == run_id)
            )
            == 0
        )

    journal_path = db_path.parent / ".orchestrator/state/history.jsonl"
    assert not journal_path.exists()


@pytest.mark.asyncio
async def test_node_detail_writer_failure_rolls_back_all_staged_read_models(
    database: tuple[async_sessionmaker[AsyncSession], Path],
) -> None:
    run_id = "node-detail-writer-rollback"
    events = _events_with_artifact(run_id)
    session_factory, db_path = database

    with pytest.raises(RuntimeError, match="injected node-detail writer failure"):
        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(
                    session,
                    maintained_read_model_writer=FailAfterNodeDetailWriter(session),
                ).append_events(run_id, 0, events)

    async with session_factory() as fresh_session:
        for model in (
            EventV2Model,
            GraphEventSummaryModel,
            GraphArtifactReferenceModel,
            GraphNodeDetailSummaryModel,
            GraphNodeDetailCollectionFactModel,
            GraphNodeDetailSummaryCheckpointModel,
        ):
            assert (
                await fresh_session.scalar(
                    select(func.count()).select_from(model).where(model.run_id == run_id)
                    if model is not EventV2Model
                    else select(func.count())
                    .select_from(EventV2Model)
                    .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                )
                == 0
            )

    journal_path = db_path.parent / ".orchestrator/state/history.jsonl"
    assert not journal_path.exists()


@pytest.mark.asyncio
async def test_projection_snapshot_writer_failure_rolls_back_all_staged_read_models(
    database: tuple[async_sessionmaker[AsyncSession], Path],
) -> None:
    run_id = "projection-snapshot-writer-rollback"
    events = _events_with_artifact(run_id)
    session_factory, db_path = database

    with pytest.raises(RuntimeError, match="injected projection snapshot writer failure"):
        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(
                    session,
                    maintained_read_model_writer=FailAfterProjectionSnapshotWriter(session),
                ).append_events(run_id, 0, events)

    async with session_factory() as fresh_session:
        assert (
            await fresh_session.scalar(
                select(func.count())
                .select_from(EventV2Model)
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
            == 0
        )
        for model in (
            GraphEventSummaryModel,
            GraphArtifactReferenceModel,
            GraphNodeDetailSummaryModel,
            GraphNodeDetailCollectionFactModel,
            GraphNodeDetailSummaryCheckpointModel,
        ):
            assert (
                await fresh_session.scalar(
                    select(func.count()).select_from(model).where(model.run_id == run_id)
                )
                == 0
            )
        assert await fresh_session.get(GraphProjectionCheckpointModel, run_id) is None
        assert await fresh_session.get(GraphProjectionSnapshotModel, run_id) is None

    journal_path = db_path.parent / ".orchestrator/state/history.jsonl"
    assert not journal_path.exists()


@pytest.mark.asyncio
async def test_usage_writer_failure_rolls_back_usage_and_all_staged_read_models(
    database: tuple[async_sessionmaker[AsyncSession], Path],
) -> None:
    run_id = "usage-writer-rollback"
    events = _events_with_usage(run_id)
    session_factory, db_path = database

    async with session_factory() as session:
        async with session.begin():
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="writer-repo",
                    status="active",
                    execution_mode="graph",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )

    with pytest.raises(RuntimeError, match="injected usage writer failure"):
        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(
                    session,
                    maintained_read_model_writer=FailAfterUsageWriter(session),
                ).append_events(run_id, 0, events)

    async with session_factory() as fresh_session:
        assert (
            await fresh_session.scalar(
                select(func.count())
                .select_from(EventV2Model)
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
            == 0
        )
        for model in (
            GraphEventSummaryModel,
            GraphArtifactReferenceModel,
            GraphNodeDetailSummaryModel,
            GraphNodeDetailCollectionFactModel,
            GraphNodeDetailSummaryCheckpointModel,
        ):
            assert (
                await fresh_session.scalar(
                    select(func.count()).select_from(model).where(model.run_id == run_id)
                )
                == 0
            )
        assert await fresh_session.get(GraphProjectionCheckpointModel, run_id) is None
        assert await fresh_session.get(GraphProjectionSnapshotModel, run_id) is None
        run = await fresh_session.get(RunModel, run_id)
        assert run is not None
        assert run.token_usage_by_model in (None, [])
        assert run.total_duration_ms in (None, 0)
        assert run.total_num_actions in (None, 0)

    journal_path = db_path.parent / ".orchestrator/state/history.jsonl"
    assert not journal_path.exists()
