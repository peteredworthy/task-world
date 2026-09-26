"""Graph and legacy lifecycle owners coexist in one disposable application."""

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
from orchestrator.workflow import InMemorySignalTransport, WorkflowService

from tests.integration.signal_helpers import DrainFn, make_drain_fn
from tests.integration.test_graph_run_driver import FixedClock, SequentialIds
from tests.integration.test_parity_linear import LINEAR_ROUTINE, _complete_task

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def mixed_app() -> AsyncGenerator[tuple[AsyncClient, DrainFn, Any], None]:
    transport = InMemorySignalTransport()
    app = create_app(db_path=":memory:", routine_dirs=[(FIXTURES, RoutineSource.LOCAL)])
    app.state.signal_transport = transport
    await init_db(app.state.engine)
    drain = make_drain_fn(app, transport)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, drain, app
    await app.state.engine.dispose()


async def _create(client: AsyncClient, mode: str, suffix: str) -> dict[str, Any]:
    response = await client.post(
        "/api/runs",
        json={
            "execution_mode": mode,
            **({"agent_runner_type": "cli_subprocess"} if mode == "legacy" else {}),
            "routine_embedded": LINEAR_ROUTINE,
            "repo_name": f"mixed-{suffix}",
            "branch": "main",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _transition(
    client: AsyncClient, drain: DrainFn, run_id: str, action: str
) -> dict[str, Any]:
    response = await client.post(f"/api/runs/{run_id}/{action}")
    assert response.status_code == 202, response.text
    await drain(run_id)
    readback = await client.get(f"/api/runs/{run_id}")
    assert readback.status_code == 200
    return readback.json()


@pytest.mark.asyncio
async def test_graph_and_legacy_lifecycles_progress_independently_in_one_database(
    mixed_app: tuple[AsyncClient, DrainFn, Any],
) -> None:
    client, drain, app = mixed_app
    graph = await _create(client, "graph", "graph")
    graph_id = graph["id"]
    clock, ids = FixedClock(), SequentialIds()
    await seed_run(
        app.state.session_factory,
        RoutineConfig.model_validate(LINEAR_ROUTINE),
        run_id=graph_id,
        clock=clock,
        id_gen=ids,
    )
    controller = GraphController(app.state.session_factory, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(
            graph_id, await controller.current_position(graph_id), command
        )

    active = await client.get(f"/api/runs/{graph_id}")
    assert active.status_code == 200
    assert active.json()["status"] == "active"
    async with app.state.session_factory() as session:
        graph_row = await RunRepository(session).get(graph_id)
        assert graph_row.status == RunStatus.DRAFT

    completed = await _create(client, "legacy", "complete")
    completed_id = completed["id"]
    assert (await _transition(client, drain, completed_id, "start"))["status"] == "active"
    for step in completed["steps"]:
        for task in step["tasks"]:
            await _complete_task(client, completed_id, task["id"], drain)
    completed_result = await client.get(f"/api/runs/{completed_id}")
    assert completed_result.json()["status"] == "completed"

    stopped = await _create(client, "legacy", "stopped")
    stopped_id = stopped["id"]
    assert (await _transition(client, drain, stopped_id, "start"))["status"] == "active"
    assert (await _transition(client, drain, stopped_id, "pause"))["status"] == "paused"
    assert (await _transition(client, drain, stopped_id, "resume"))["status"] == "active"
    assert (await _transition(client, drain, stopped_id, "cancel"))["status"] == "cancelled"

    failed = await _create(client, "legacy", "failed")
    failed_id = failed["id"]
    assert (await _transition(client, drain, failed_id, "start"))["status"] == "active"
    async with app.state.session_factory() as session:
        await WorkflowService(session).apply_fail_run(failed_id, reason="scripted_failure")
    failed_result = await client.get(f"/api/runs/{failed_id}")
    assert failed_result.json()["status"] == "failed"

    graph_readback = await client.get(f"/api/runs/{graph_id}")
    assert graph_readback.json()["status"] == "active"
    async with app.state.session_factory() as session:
        graph_row = await RunRepository(session).get(graph_id)
        assert graph_row.status == RunStatus.DRAFT
        store = SqliteEventStore(session)
        graph_events = await store.get_stream(graph_id)
        assert not any(event.event_type == "run_status_changed" for event in graph_events)
        for legacy_id in (completed_id, stopped_id, failed_id):
            legacy_events = await store.get_stream(legacy_id)
            assert any(event.event_type == "run_status_changed" for event in legacy_events)
