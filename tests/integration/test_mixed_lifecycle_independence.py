"""Graph lifecycle views stay independent across runs in one database."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource, RunStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.db import RunRepository, SqliteEventStore, init_db
from orchestrator.graph_runtime import GraphController, seed_run
from orchestrator.workflow import InMemorySignalTransport

from tests.integration.test_graph_run_driver import FixedClock, SequentialIds

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"
GRAPH_ROUTINE = {
    "id": "graph-lifecycle-independence",
    "name": "Graph Lifecycle Independence",
    "steps": [
        {
            "id": "S-01",
            "title": "One step",
            "tasks": [
                {
                    "id": "T-01",
                    "title": "One task",
                    "requirements": [{"id": "R1", "desc": "Complete the task"}],
                }
            ],
        }
    ],
}


@pytest.fixture
async def mixed_app() -> AsyncGenerator[tuple[AsyncClient, Any], None]:
    transport = InMemorySignalTransport()
    app = create_app(db_path=":memory:", routine_dirs=[(FIXTURES, RoutineSource.LOCAL)])
    app.state.signal_transport = transport
    await init_db(app.state.engine)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app
    await app.state.engine.dispose()


async def _create(client: AsyncClient, suffix: str) -> dict[str, Any]:
    response = await client.post(
        "/api/runs",
        json={
            "execution_mode": "graph",
            "routine_embedded": GRAPH_ROUTINE,
            "repo_name": f"mixed-{suffix}",
            "branch": "main",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.asyncio
async def test_graph_lifecycles_progress_independently_in_one_database(
    mixed_app: tuple[AsyncClient, Any],
) -> None:
    client, app = mixed_app
    active_run = await _create(client, "active")
    paused_run = await _create(client, "paused")
    active_id = active_run["id"]
    paused_id = paused_run["id"]
    clock, ids = FixedClock(), SequentialIds()
    routine = RoutineConfig.model_validate(GRAPH_ROUTINE)
    for run_id in (active_id, paused_id):
        await seed_run(app.state.session_factory, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(app.state.session_factory, clock, ids, auto_dispatch=False)
    for run_id in (active_id, paused_id):
        for command in ("accept_run", "start"):
            await controller.handle_command(
                run_id, await controller.current_position(run_id), command
            )
    for _ in range(2):
        await controller.handle_command(
            paused_id, await controller.current_position(paused_id), "pause"
        )

    active = await client.get(f"/api/runs/{active_id}")
    paused = await client.get(f"/api/runs/{paused_id}")
    assert active.status_code == paused.status_code == 200
    assert active.json()["status"] == "active"
    assert paused.json()["status"] == "paused"
    async with app.state.session_factory() as session:
        active_row = await RunRepository(session).get(active_id)
        paused_row = await RunRepository(session).get(paused_id)
        assert active_row.status == paused_row.status == RunStatus.DRAFT
        store = SqliteEventStore(session)
        for run_id in (active_id, paused_id):
            graph_events = await store.get_stream(run_id)
            assert not any(event.event_type == "run_status_changed" for event in graph_events)
