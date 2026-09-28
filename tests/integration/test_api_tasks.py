"""Integration tests for task API endpoints.

Each test gets its own FastAPI app and in-memory database; ``create_app`` is
cheap because compiled routes are cached and grafted onto every new app. No
cross-test naming discipline is needed here — hardcoded names and global
collection assertions are safe. See ``tests/integration/conftest.py``.
"""

from pathlib import Path

from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow import SignalConsumer, WorkflowService
from tests.integration.conftest import cleanup_runs_for_repo
from tests.integration.signal_helpers import DrainFn

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def client_and_drain(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    repo_name: str,
) -> AsyncGenerator[tuple[AsyncClient, DrainFn], None]:
    """Shared module-scoped client + drain. Cancels this test's runs on teardown."""
    client, drain, _, _, _ = _shared_app_fixture
    yield client, drain
    await cleanup_runs_for_repo(client, repo_name)


@pytest.fixture
async def client(client_and_drain: tuple[AsyncClient, DrainFn]) -> AsyncClient:
    return client_and_drain[0]


@pytest.fixture
async def db_backed_client_and_consumer() -> AsyncGenerator[
    tuple[AsyncClient, SignalConsumer], None
]:
    """Per-test fixture (NOT shared) for the SignalConsumer-backed test only."""
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    await init_db(app.state.engine)

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    consumer = SignalConsumer(app.state.session_factory, create_service)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, consumer
    await app.state.engine.dispose()


async def _setup_active_run(
    client: AsyncClient,
    repo_name: str,
    drain: DrainFn | None = None,
) -> tuple[str, str]:
    """Create a run and start it, returning (run_id, task_id).

    Pass the per-test ``repo_name`` fixture so the created run is isolated
    from other tests sharing this module's app/DB.
    """
    resp = await client.post(
        "/api/runs",
        json={
            "routine_id": "simple-routine",
            "repo_name": repo_name,
            "branch": "main",
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
        },
    )
    run_id = resp.json()["id"]
    task_id = resp.json()["steps"][0]["tasks"][0]["id"]

    start_resp = await client.post(f"/api/runs/{run_id}/start")
    assert start_resp.status_code == 202
    if drain is not None:
        await drain(run_id)
    return run_id, task_id


async def test_get_task(client: AsyncClient, repo_name: str) -> None:
    run_id, task_id = await _setup_active_run(client, repo_name)

    response = await client.get(f"/api/runs/{run_id}/tasks/{task_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == task_id
    assert data["status"] == "pending"
    assert len(data["checklist"]) == 1
    assert data["checklist"][0]["req_id"] == "R1"
    assert data["max_attempts"] == 3


async def test_draft_without_runner_does_not_offer_or_accept_start(
    client: AsyncClient, repo_name: str
) -> None:
    created = await client.post(
        "/api/runs",
        json={
            "routine_id": "simple-routine",
            "repo_name": repo_name,
            "branch": "main",
            "execution_mode": "legacy",
        },
    )
    assert created.status_code == 201
    run_id = created.json()["id"]
    assert "start" not in created.json()["available_actions"]
    rejected = await client.post(f"/api/runs/{run_id}/start")
    assert rejected.status_code == 409
    assert (await client.get(f"/api/runs/{run_id}")).json()["status"] == "draft"


async def test_get_task_not_found(client: AsyncClient, repo_name: str) -> None:
    run_id, _ = await _setup_active_run(client, repo_name)
    response = await client.get(f"/api/runs/{run_id}/tasks/nonexistent")
    assert response.status_code == 404


async def test_checklist_not_found(
    client_and_drain: tuple[AsyncClient, DrainFn], repo_name: str
) -> None:
    client, drain = client_and_drain
    run_id, task_id = await _setup_active_run(client, repo_name, drain)
    resp = await client.patch(
        f"/api/runs/{run_id}/tasks/{task_id}/checklist/NONEXISTENT",
        json={"status": "done"},
    )
    assert resp.status_code == 404


async def test_run_not_found_for_task(client: AsyncClient) -> None:
    resp = await client.get("/api/runs/nonexistent/tasks/whatever")
    assert resp.status_code == 404


async def test_legacy_task_prompt_route_is_removed(
    client_and_drain: tuple[AsyncClient, DrainFn], repo_name: str
) -> None:
    client, drain = client_and_drain
    run_id, task_id = await _setup_active_run(client, repo_name, drain)
    response = await client.get(f"/api/runs/{run_id}/tasks/{task_id}/prompt")
    assert response.status_code == 404


async def _setup_graph_run(client: AsyncClient, repo_name: str) -> str:
    """Create a graph execution_mode run (not started) and return its run_id.

    Legacy task endpoints must reject these before touching ``run.steps``
    (which graph runs never populate), so no task needs to exist.
    """
    resp = await client.post(
        "/api/runs",
        json={
            "routine_id": "simple-routine",
            "repo_name": repo_name,
            "branch": "main",
            "execution_mode": "graph",
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def test_legacy_task_endpoints_reject_graph_execution_mode(
    client: AsyncClient, repo_name: str
) -> None:
    """Retained task-phase endpoints in this router are legacy-only.

    Graph runs have their own task-detail equivalent at
    ``/api/runs/{run_id}/graph/nodes/{node_id}``; hitting a legacy task
    endpoint against a graph run must return a deliberate 409, not an
    accidental 404 from an empty ``run.steps``.
    """
    run_id = await _setup_graph_run(client, repo_name)
    task_id = "nonexistent-task"

    calls = [
        ("GET", f"/api/runs/{run_id}/tasks/{task_id}", None),
        ("POST", f"/api/runs/{run_id}/tasks/{task_id}/start", None),
        (
            "POST",
            f"/api/runs/{run_id}/tasks/{task_id}/complete-recovery",
            {"outcome": "retry"},
        ),
        ("POST", f"/api/runs/{run_id}/tasks/{task_id}/retry", None),
        (
            "PATCH",
            f"/api/runs/{run_id}/tasks/{task_id}/checklist/R1",
            {"status": "done"},
        ),
        (
            "PUT",
            f"/api/runs/{run_id}/tasks/{task_id}/checklist/R1/grade",
            {"grade": "A"},
        ),
        ("GET", f"/api/runs/{run_id}/tasks/{task_id}/attempts/1/logs", None),
        (
            "POST",
            f"/api/runs/{run_id}/tasks/{task_id}/escalate",
            {"requirement_id": "R1", "reason": "cannot fulfill"},
        ),
        ("POST", f"/api/runs/{run_id}/tasks/{task_id}/approve", {"comment": ""}),
        ("POST", f"/api/runs/{run_id}/tasks/{task_id}/reject", {"reason": "no"}),
    ]

    for method, url, json_body in calls:
        resp = await client.request(method, url, json=json_body)
        assert resp.status_code == 409, f"{method} {url} -> {resp.status_code}: {resp.text}"
        assert "execution_mode='graph'" in resp.json()["detail"]

    removed = await client.post(f"/api/runs/{run_id}/tasks/{task_id}/complete-verification")
    assert removed.status_code == 404
    removed_submit = await client.post(f"/api/runs/{run_id}/tasks/{task_id}/submit")
    assert removed_submit.status_code == 404
    removed_force_accept = await client.post(
        f"/api/runs/{run_id}/tasks/{task_id}/force-accept", json={"comment": ""}
    )
    assert removed_force_accept.status_code == 404
