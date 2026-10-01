"""Operator discard uses tombstones without replaying or reviving broken runs."""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from orchestrator.api import create_app, advance_graph_archival_maintenance_once
from orchestrator.config import RoutineSource
from orchestrator.db import (
    SqliteEventStore,
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    RunModel,
    init_db,
)
from orchestrator.graph_runtime import pending_graph_lifecycle_run_ids
from tests.integration.test_api_runs import _create_run
from orchestrator.workflow import EventSignalTransport


@pytest.mark.graph_qualification
async def test_discard_requires_execution_disabled_server_and_retains_broken_source(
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
        run = await _create_run(client, "unavailable-repo", execution_mode="graph")
        run_id = run["id"]
        async with normal.state.session_factory() as session:
            row = await session.get(RunModel, run_id)
            assert row is not None
            row.status = "active"
            malformed = EventV2Model(
                aggregate_id=f"graph:{run_id}",
                event_type="unknown_broken_graph_event",
                payload='{"retained":"invalid source"}',
                timestamp="2026-09-29T00:00:00Z",
                version=1,
            )
            session.add(malformed)
            session.add(
                GraphArchivalViewCheckpointModel(run_id=run_id, position=0, target_position=1)
            )
            session.add(
                EventV2Model(
                    aggregate_id=run_id,
                    event_type="graph_lifecycle_obligation_accepted",
                    payload='{"obligation_id":"pending"}',
                    timestamp="2026-09-29T00:00:00Z",
                    version=2,
                )
            )
            session.add(
                EventV2Model(
                    aggregate_id=run_id,
                    event_type="signal_enqueued",
                    payload='{"signal_type":"run_start"}',
                    timestamp="2026-09-29T00:00:00Z",
                    version=3,
                )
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
            assert retained == '{"retained":"invalid source"}'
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
            assert (
                await session.scalar(
                    select(EventV2Model.payload).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_enqueued",
                    )
                )
                == '{"signal_type":"run_start"}'
            )
        assert await advance_graph_archival_maintenance_once(maintenance) is False
