"""Graph-derived step fields in the run API response."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow import InMemorySignalTransport
from tests.integration.signal_helpers import DrainFn, make_drain_fn

pytestmark = pytest.mark.slow
FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


# ============================================================================
# API Surface Tests - Verify skip-step endpoint and response schema
# ============================================================================


@pytest.fixture
async def client_and_drain() -> AsyncGenerator[tuple[AsyncClient, DrainFn], None]:
    """Create an async test client with in-memory database and signal drain for API tests."""
    signal_transport = InMemorySignalTransport()
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    app.state.signal_transport = signal_transport
    await init_db(app.state.engine)
    asgi = ASGITransport(app=app)  # type: ignore[arg-type]
    drain = make_drain_fn(app, signal_transport)
    async with AsyncClient(transport=asgi, base_url="http://test") as c:
        yield c, drain
    await app.state.engine.dispose()


@pytest.fixture
async def api_client(client_and_drain: tuple[AsyncClient, DrainFn]) -> AsyncClient:
    """Backward-compatible fixture that returns just the client."""
    client, _ = client_and_drain
    return client


async def _create_graph_run_for_step_response(client: AsyncClient) -> tuple[str, str]:
    """Create a graph run and read its steps through the existing API shape."""
    routine_config = {
        "id": "test-manual-gate-api",
        "name": "test-manual-gate-api",
        "steps": [
            {
                "id": "step1",
                "title": "Step 1",
                "tasks": [
                    {
                        "id": "task1",
                        "title": "Task 1",
                        "instructions": "Build something",
                        "requirements": [{"id": "R1", "desc": "Complete task 1"}],
                    }
                ],
            },
            {
                "id": "step2",
                "title": "Step 2",
                "tasks": [
                    {
                        "id": "task2",
                        "title": "Task 2",
                        "instructions": "Build something else",
                    }
                ],
            },
        ],
    }

    # Create run
    create_resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "graph",
            "repo_name": "test-repo",
            "branch": "main",
            "routine_embedded": routine_config,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    run_id = create_resp.json()["id"]

    run_resp = await client.get(f"/api/runs/{run_id}")
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["execution_mode"] == "graph"
    step2_id = run_data["steps"][1]["id"]

    return run_id, step2_id


@pytest.mark.asyncio
class TestGraphStepAPISurface:
    """API-level tests for graph-derived step response fields."""

    async def test_get_run_response_includes_skipped_field_on_steps(
        self, client_and_drain: tuple[AsyncClient, DrainFn]
    ) -> None:
        """Verify GET /runs/{id} response includes skipped field on steps."""
        api_client, _ = client_and_drain
        run_id, _ = await _create_graph_run_for_step_response(api_client)

        # Get the run
        run_resp = await api_client.get(f"/api/runs/{run_id}")
        assert run_resp.status_code == 200

        run_data = run_resp.json()
        assert "steps" in run_data

        # Verify all steps have skipped field
        for step in run_data["steps"]:
            assert "skipped" in step
            assert isinstance(step["skipped"], bool)

    async def test_get_run_response_includes_skip_reason_field_on_steps(
        self, client_and_drain: tuple[AsyncClient, DrainFn]
    ) -> None:
        """Verify GET /runs/{id} response includes skip_reason field on steps."""
        api_client, _ = client_and_drain
        run_id, _ = await _create_graph_run_for_step_response(api_client)

        # Get the run
        run_resp = await api_client.get(f"/api/runs/{run_id}")
        assert run_resp.status_code == 200

        run_data = run_resp.json()

        # Verify all steps have skip_reason field
        for step in run_data["steps"]:
            assert "skip_reason" in step
            assert step["skip_reason"] is None or isinstance(step["skip_reason"], str)

    async def test_get_run_response_includes_condition_field_on_steps(
        self, client_and_drain: tuple[AsyncClient, DrainFn]
    ) -> None:
        """Verify GET /runs/{id} response includes condition field on steps."""
        api_client, _ = client_and_drain
        run_id, _ = await _create_graph_run_for_step_response(api_client)

        # Get the run
        run_resp = await api_client.get(f"/api/runs/{run_id}")
        assert run_resp.status_code == 200

        run_data = run_resp.json()

        # Verify all steps have condition field
        for step in run_data["steps"]:
            assert "condition" in step
            # condition can be None or a dict with condition data
