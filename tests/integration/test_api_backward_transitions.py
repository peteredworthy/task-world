"""Integration tests for backward transition API."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow import InMemorySignalTransport

from tests.integration.signal_helpers import DrainFn, make_drain_fn

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def client_and_drain() -> AsyncGenerator[tuple[AsyncClient, DrainFn], None]:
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
async def client(client_and_drain: tuple[AsyncClient, DrainFn]) -> AsyncClient:
    c, _ = client_and_drain
    return c


async def test_transition_backward_invalid_target_out_of_bounds(client: AsyncClient) -> None:
    """Test backward transition with out of bounds target."""
    # Create a run with 2 steps
    routine = {
        "id": "test-routine",
        "name": "Test Routine",
        "steps": [
            {
                "id": "step-1",
                "title": "Step 1",
                "tasks": [
                    {
                        "id": "task-1",
                        "title": "Task 1",
                        "task_context": "Context 1",
                        "requirements": [{"id": "req-1", "desc": "Requirement 1"}],
                    }
                ],
            },
            {
                "id": "step-2",
                "title": "Step 2",
                "tasks": [
                    {
                        "id": "task-2",
                        "title": "Task 2",
                        "task_context": "Context 2",
                        "requirements": [{"id": "req-2", "desc": "Requirement 2"}],
                    }
                ],
            },
        ],
    }

    create_resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "routine_embedded": routine,
            "repo_name": "/tmp/test-project",
            "branch": "main",
        },
    )
    assert create_resp.status_code == 201
    run_id = create_resp.json()["id"]

    # Try to transition to invalid index (5 is out of bounds)
    backward_resp = await client.post(
        f"/api/runs/{run_id}/transition-back", json={"target_step_index": 5}
    )
    assert backward_resp.status_code == 409


async def test_transition_backward_invalid_target_forward(client: AsyncClient) -> None:
    """Test that transitioning forward is rejected."""
    # Create a run with 2 steps
    routine = {
        "id": "test-routine",
        "name": "Test Routine",
        "steps": [
            {
                "id": "step-1",
                "title": "Step 1",
                "tasks": [
                    {
                        "id": "task-1",
                        "title": "Task 1",
                        "task_context": "Context 1",
                        "requirements": [{"id": "req-1", "desc": "Requirement 1"}],
                    }
                ],
            },
            {
                "id": "step-2",
                "title": "Step 2",
                "tasks": [
                    {
                        "id": "task-2",
                        "title": "Task 2",
                        "task_context": "Context 2",
                        "requirements": [{"id": "req-2", "desc": "Requirement 2"}],
                    }
                ],
            },
        ],
    }

    create_resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "routine_embedded": routine,
            "repo_name": "/tmp/test-project",
            "branch": "main",
        },
    )
    assert create_resp.status_code == 201
    run_id = create_resp.json()["id"]

    # Current step is 0, try to transition to 1 (forward, should fail)
    backward_resp = await client.post(
        f"/api/runs/{run_id}/transition-back", json={"target_step_index": 1}
    )
    assert backward_resp.status_code == 409
