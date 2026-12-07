"""Current graph corruption cannot be presented as a new draft or empty counts."""

import asyncio
import json
import threading
from uuid import uuid4
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, event

from orchestrator.api import create_app, run_graph_startup_recovery_once
from orchestrator.db import (
    EventV2Model,
    create_engine,
    create_session_factory,
    GraphEventSummaryModel,
    GraphArchivalViewCheckpointModel,
    GraphArtifactReferenceModel,
    GraphNodeDetailSummaryModel,
    GraphNodeDetailCollectionFactModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphOutboxModel,
    GraphTopologyViewEntryModel,
    GraphFinalBlockerViewEntryModel,
    GraphRegionViewEntryModel,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
    GraphRuntimeSupervisionModel,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope
from orchestrator.graph_runtime import (
    GraphController,
    GraphReadModelUnavailable,
    GraphEventStore,
    graph_aggregate_id,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.workflow import GraphRunFinalizer, SignalConsumer
from tests.integration import test_graph_lifecycle_product_readback as lifecycle_support
from tests.integration.test_graph_run_driver import (
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _create_service,
    _driver,
    _init_repo,
    _routine,
)


graph_file_db = lifecycle_support.graph_file_db

CURRENT_VIEW_PATHS = (
    "graph",
    "graph/scheduler",
    "graph/decisions",
    "graph/gate-cleanup",
    "graph/runtime-health",
    "graph/topology",
    "graph/final-blockers",
    "graph/regions",
    "graph/patches",
    "graph/events",
    "graph/events?payload_mode=full",
    "graph/file-state",
    "graph/nodes/unavailable-node",
    "evidence-digest",
)


async def _assert_current_views_unavailable(client: AsyncClient, run_id: str) -> None:
    responses = {
        path: await client.get(f"/api/runs/{run_id}/{path}") for path in CURRENT_VIEW_PATHS
    }
    assert {path: response.status_code for path, response in responses.items()} == dict.fromkeys(
        CURRENT_VIEW_PATHS, 503
    ), {path: (response.status_code, response.text[:200]) for path, response in responses.items()}
    assert all(
        response.json()["detail"]["reason"] == "history_incomplete"
        for response in responses.values()
    )


async def _assert_empty_draft_views(client: AsyncClient, run_id: str) -> None:
    for path in CURRENT_VIEW_PATHS:
        response = await client.get(f"/api/runs/{run_id}/{path}")
        assert response.status_code == (404 if "/nodes/" in path else 200), (path, response.text)
    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.json()["event_count"] == 0
    assert graph.json()["node_states"] == {}


@pytest.mark.graph_qualification
async def test_accepted_initial_tree_before_graph_seed_allows_api_start_and_applied_obligation(
    graph_file_db, tmp_path: Path
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "pre-seed-baseline"
    _init_repo(repo)
    run_id = "pre-seed-baseline"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    await GraphRunFinalizer(sessions).ensure_initial_baseline(run_id)

    dispatch_order: list[str] = []
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )
    consumer = SignalConsumer(sessions, _create_service, graph_runner=driver.run)
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            detail = await client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["status"] == "draft"
            await _assert_empty_draft_views(client, run_id)
            start = await client.post(f"/api/runs/{run_id}/start")
            assert start.status_code == 202, start.text

            await consumer._process_run(run_id)
            owned_task = consumer._graph_driver_tasks.get(run_id)
            assert owned_task is not None
            # Both managed phases and joined cleanup share the lifecycle
            # completion hang guard under parallel qualification load.
            await asyncio.wait_for(owned_task, timeout=30)
            await consumer._process_run(run_id)

            completed = await client.get(f"/api/runs/{run_id}")
            assert completed.status_code == 200, completed.text
            assert completed.json()["status"] == "completed"
        assert dispatch_order == ["worker", "verifier"]
        async with sessions() as session:
            receipts = await session.scalars(
                select(EventV2Model.payload).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_lifecycle_obligation_resolved",
                )
            )
            assert [json.loads(payload)["status"] for payload in receipts] == ["applied"]

            # A finalization receipt, unlike the initial baseline, proves this
            # graph existed even if its authority and all other evidence vanish.
            await session.execute(
                delete(EventV2Model).where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            )
            for model in (
                GraphEventSummaryModel,
                GraphProjectionCheckpointModel,
                GraphProjectionSnapshotModel,
                GraphRuntimeSupervisionModel,
                GraphArchivalViewCheckpointModel,
                GraphArtifactReferenceModel,
                GraphNodeDetailSummaryModel,
                GraphNodeDetailCollectionFactModel,
                GraphNodeDetailSummaryCheckpointModel,
                GraphOutboxModel,
                GraphTopologyViewEntryModel,
                GraphFinalBlockerViewEntryModel,
                GraphRegionViewEntryModel,
            ):
                await session.execute(delete(model).where(model.run_id == run_id))
            await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            unavailable = await client.get(f"/api/runs/{run_id}")
            assert unavailable.status_code == 503, unavailable.text
            assert unavailable.json()["detail"]["reason"] == "history_incomplete"
            await _assert_current_views_unavailable(client, run_id)
    finally:
        await consumer.stop()
        await app.state.engine.dispose()


async def _assert_unavailable(graph_file_db, tmp_path: Path, damage: str) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "current-repo"
    _init_repo(repo)
    run_id = f"damaged-{damage}"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    async with sessions() as session:
        graph_rows = delete(EventV2Model).where(
            EventV2Model.aggregate_id == graph_aggregate_id(run_id)
        )
        summaries = delete(GraphEventSummaryModel).where(GraphEventSummaryModel.run_id == run_id)
        if damage == "truncated_tail":
            graph_rows = graph_rows.where(EventV2Model.version > 1)
            summaries = summaries.where(GraphEventSummaryModel.position > 1)
        if damage == "matching_gap":
            graph_rows = graph_rows.where(EventV2Model.version == 1)
            summaries = summaries.where(GraphEventSummaryModel.position == 1)
        await session.execute(graph_rows)
        if damage != "authority":
            await session.execute(summaries)
        await session.commit()

    async with sessions() as session:
        with pytest.raises(GraphReadModelUnavailable):
            await read_graph_lifecycle_view(session, run_id)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            fleet = await client.get("/api/runs/fleet")
            assert fleet.status_code == 200, fleet.text
            body = fleet.json()
            assert body["status_complete"] is False
            assert body["running_count"] is None
            assert body["attention_complete"] is False
            assert body["unknown_attention_count"] == 1
            assert body["runs"][0]["status"] == "unknown"
            detail = await client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 503, detail.text
            trace = await client.get(f"/api/runs/{run_id}/trace")
            assert trace.status_code == 503, trace.text
            pending = await client.get(f"/api/runs/{run_id}/pending-actions")
            assert pending.status_code == 503, pending.text
            await _assert_current_views_unavailable(client, run_id)
            health = await client.get(f"/api/runs/{run_id}/graph/health")
            assert health.status_code == 200, health.text
            assert health.json()["facts_status"] == "unavailable"
    finally:
        await app.state.engine.dispose()


@pytest.mark.graph_qualification
async def test_erased_canonical_history_is_unavailable(graph_file_db, tmp_path: Path) -> None:
    await _assert_unavailable(graph_file_db, tmp_path, "authority")


@pytest.mark.graph_qualification
async def test_erased_history_and_summaries_are_not_a_new_draft(
    graph_file_db, tmp_path: Path
) -> None:
    await _assert_unavailable(graph_file_db, tmp_path, "authority_and_summaries")


@pytest.mark.graph_qualification
async def test_matching_gap_in_authority_and_summaries_is_unavailable(
    graph_file_db, tmp_path: Path
) -> None:
    await _assert_unavailable(graph_file_db, tmp_path, "matching_gap")


@pytest.mark.graph_qualification
async def test_truncated_authority_and_summaries_cannot_return_empty_current_views(
    graph_file_db, tmp_path: Path
) -> None:
    await _assert_unavailable(graph_file_db, tmp_path, "truncated_tail")


@pytest.mark.graph_qualification
async def test_uninitialized_graph_draft_keeps_valid_empty_current_views(
    graph_file_db, tmp_path: Path
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "draft-repo"
    _init_repo(repo)
    await _create_graph_run(sessions, _routine(), run_id="valid-draft", repo=repo)
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _assert_empty_draft_views(client, "valid-draft")
    finally:
        await app.state.engine.dispose()


@pytest.mark.graph_qualification
async def test_startup_recovery_cannot_replace_high_water_evidence_from_truncated_authority(
    graph_file_db, tmp_path: Path
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "truncated-recovery-repo"
    _init_repo(repo)
    run_id = "truncated-recovery"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    seeded = await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    await controller.handle_command(run_id, seeded.projection_position, "accept_run")
    async with sessions() as session:
        high_water = await GraphEventStore(session).current_position(run_id)
        assert high_water > 1
        await session.execute(
            delete(EventV2Model).where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id), EventV2Model.version > 1
            )
        )
        await session.execute(
            delete(GraphEventSummaryModel).where(
                GraphEventSummaryModel.run_id == run_id, GraphEventSummaryModel.position > 1
            )
        )
        await session.commit()
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
    consumer = SignalConsumer(sessions, _create_service)
    app.state.signal_consumer = consumer
    try:
        await run_graph_startup_recovery_once(app)
        async with sessions() as session:
            snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
            assert snapshot is not None and snapshot.position == high_water
            with pytest.raises(GraphReadModelUnavailable):
                await GraphEventStore(session).rebuild_read_models(run_id)
            await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _assert_current_views_unavailable(client, run_id)
    finally:
        await consumer.stop()
        await app.state.engine.dispose()


@pytest.mark.graph_qualification
async def test_pending_archival_generation_preserves_history_loss_evidence(
    graph_file_db, tmp_path: Path
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "pending-archival-repo"
    _init_repo(repo)
    run_id = "pending-archival"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    # A dirty archival target is accepted graph position evidence even before
    # the new generation has published any rows or advanced its checkpoint.
    async with sessions() as session:
        session.add(GraphArchivalViewCheckpointModel(run_id=run_id, position=0, target_position=19))
        await session.commit()
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _assert_current_views_unavailable(client, run_id)
    finally:
        await app.state.engine.dispose()


@pytest.mark.graph_qualification
async def test_committed_concurrent_append_does_not_make_complete_graph_history_unavailable(
    graph_file_db, tmp_path: Path
) -> None:
    engine, sessions = graph_file_db
    repo = tmp_path / "concurrent-history-repo"
    _init_repo(repo)
    run_id = "concurrent-projection"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    seeded = await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
    await controller.handle_command(run_id, accepted.projection_position, "start")

    write_now, writer_done = threading.Event(), threading.Event()
    writer_errors: list[BaseException] = []
    observed: list[str] = []

    def append_from_real_writer() -> None:
        async def append() -> None:
            other_engine = create_engine(tmp_path / "graph-lifecycle-product.db")
            try:
                async with create_session_factory(other_engine)() as session:
                    store = GraphEventStore(session)
                    position = await store.current_position(run_id)
                    await store.append_events(
                        run_id,
                        position,
                        [
                            EventEnvelope(
                                event_id=uuid4().hex,
                                run_id=run_id,
                                position=-1,
                                event_type="node_created",
                                schema_version=1,
                                actor=Actor(kind=ActorKind.CONTROLLER),
                                timestamp=clock.now(),
                                payload={
                                    "node_id": "concurrent-worker",
                                    "kind": "worker",
                                    "state": "planned",
                                },
                            )
                        ],
                    )
                    await session.commit()
            finally:
                await other_engine.dispose()

        try:
            assert write_now.wait(10), "reader did not reach its authority query"
            asyncio.run(append())
        except BaseException as error:
            writer_errors.append(error)
        finally:
            writer_done.set()

    writer = threading.Thread(target=append_from_real_writer)
    writer.start()

    def append_after_authority_query(_connection, _cursor, statement, _parameters, _context, _many):
        normalized = statement.lower()
        if not observed and all(
            part in normalized for part in ("count(", "max(", "events_v2", "version")
        ):
            observed.append(statement)
            write_now.set()
            assert writer_done.wait(10), "real writer failed to commit"

    event.listen(engine.sync_engine, "after_cursor_execute", append_after_authority_query)
    app = None
    try:
        app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"), spawn_agents=False)
        app.state.session_factory = sessions
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/runs/{run_id}/graph")
            assert response.status_code == 200, response.text
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", append_after_authority_query)
        writer.join(timeout=15)
        if app is not None:
            await app.state.engine.dispose()
    assert observed and not writer_errors
