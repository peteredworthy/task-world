"""Operator discard uses tombstones without replaying or reviving broken runs."""

from pathlib import Path
import json

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from orchestrator.api import create_app, advance_graph_archival_maintenance_once
from orchestrator.config import RoutineSource
from orchestrator.db import (
    SqliteEventStore,
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    init_db,
    create_wired_event_store_v2,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import GraphEventStore, pending_graph_lifecycle_run_ids
from tests.integration.test_api_runs import _create_run
from orchestrator.workflow import (
    EventSignalTransport,
    GraphLifecycleObligationAccepted,
    SignalEnqueued,
)
from tests.unit.graph_test_utils import canonical_event_payload


@pytest.mark.graph_qualification
async def test_discard_requires_execution_disabled_server_and_retains_unavailable_graph_source(
    tmp_path: Path,
) -> None:
    db = str(tmp_path / "discard.db")
    normal = create_app(
        db_path=db,
        auth_disabled=True,
        spawn_agents=False,
        routine_dirs=[(Path(__file__).parents[1] / "fixtures/routines", RoutineSource.LOCAL)],
    )
    await init_db(normal.state.engine)
    async with AsyncClient(transport=ASGITransport(app=normal), base_url="http://test") as client:
        run = await _create_run(client, "unavailable-repo")
        run_id = run["id"]
        async with normal.state.session_factory() as session:
            # The source format is supported, but its compact readback is stale.
            # Maintenance must discard unavailable current graph data without
            # inventing a lifecycle or applying the pending start obligation.
            await GraphEventStore(session).append_events(
                run_id,
                0,
                [
                    EventEnvelope(
                        event_id="retained-current-graph",
                        run_id=run_id,
                        position=-1,
                        event_type="run_lifecycle_changed",
                        schema_version=1,
                        actor=Actor(kind=ActorKind.CONTROLLER),
                        timestamp=FakeClock().now(),
                        payload=canonical_event_payload(
                            "run_lifecycle_changed", {"to_state": "active"}
                        ),
                    )
                ],
            )
            checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
            assert checkpoint is not None
            checkpoint.position = 0
            checkpoint.target_position = 1
            await create_wired_event_store_v2(session).append(
                [
                    GraphLifecycleObligationAccepted(
                        run_id=run_id,
                        obligation_id="pending",
                        signal_type="run_start",
                        enqueued_position=2,
                    ),
                    SignalEnqueued(run_id=run_id, signal_type="run_start"),
                ]
            )
            await session.commit()
        assert (await client.delete(f"/api/runs/{run_id}?discard=true")).status_code == 409
        assert (await client.delete(f"/api/runs/{run_id}")).status_code == 409
    await normal.state.engine.dispose()

    maintenance = create_app(db_path=db, auth_disabled=True, maintenance_mode=True)
    async with maintenance.router.lifespan_context(maintenance):
        assert not hasattr(maintenance.state, "signal_consumer")
        assert not hasattr(maintenance.state, "graph_recovery_task")
        assert not hasattr(maintenance.state, "graph_archival_maintenance_task")
        async with AsyncClient(
            transport=ASGITransport(app=maintenance), base_url="http://test"
        ) as client:
            assert (await client.post(f"/api/runs/{run_id}/start", json={})).status_code == 503
            assert (await client.delete(f"/api/runs/{run_id}?discard=nonsense")).status_code == 422
            assert (await client.delete(f"/api/runs/{run_id}?discard=true")).status_code == 204
            assert (await client.get(f"/api/runs/{run_id}")).status_code == 404
        async with maintenance.state.session_factory() as session:
            retained = await session.scalar(
                select(EventV2Model.payload).where(EventV2Model.aggregate_id == f"graph:{run_id}")
            )
            assert retained is not None
            assert json.loads(retained)["event_id"] == "retained-current-graph"
            assert (
                await session.scalar(
                    select(EventV2Model.event_type).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "run_deleted",
                    )
                )
                == "run_deleted"
            )
            assert await pending_graph_lifecycle_run_ids(session, include_blocked=True) == []
            transport = EventSignalTransport(SqliteEventStore(session))
            assert await transport.pending(run_id) == []
            assert await transport.drain(run_id) == []
            retained_signal = await session.scalar(
                select(EventV2Model.payload).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_enqueued",
                )
            )
            assert retained_signal is not None
            assert json.loads(retained_signal)["signal_type"] == "run_start"

        assert await advance_graph_archival_maintenance_once(maintenance) is False
