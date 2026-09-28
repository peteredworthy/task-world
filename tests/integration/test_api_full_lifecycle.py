"""Integration tests for retained legacy task API and run cancellation behavior."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi import FastAPI

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow.locks import InMemoryLockManager
from orchestrator.workflow import InMemorySignalTransport
from tests.integration.signal_helpers import DrainFn, make_drain_fn

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def client_and_drain() -> AsyncGenerator[tuple[AsyncClient, DrainFn], None]:
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    await init_db(app.state.engine)
    transport_obj = InMemorySignalTransport()
    app.state.signal_transport = transport_obj
    drain = make_drain_fn(app, transport_obj)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, drain
    await app.state.engine.dispose()


@pytest.fixture
async def client(client_and_drain: tuple[AsyncClient, DrainFn]) -> AsyncClient:
    return client_and_drain[0]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_run(
    client: AsyncClient,
    routine_id: str = "simple-routine",
    repo_name: str = "proj-1",
    branch: str = "main",
    **extra: Any,
) -> dict[str, Any]:
    """Create a run via POST and return the response body."""
    body: dict[str, Any] = {
        "routine_id": routine_id,
        "repo_name": repo_name,
        "branch": branch,
        "execution_mode": "legacy",
        "agent_runner_type": "cli_subprocess",
        **extra,
    }
    resp = await client.post("/api/runs", json=body)
    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    return resp.json()


async def _start_run(
    client: AsyncClient, run_id: str, drain: DrainFn | None = None
) -> dict[str, Any]:
    resp = await client.post(f"/api/runs/{run_id}/start")
    assert resp.status_code == 202, f"Failed to start run: {resp.text}"
    if drain is not None:
        await drain(run_id)
    resp2 = await client.get(f"/api/runs/{run_id}")
    assert resp2.status_code == 200
    return resp2.json()


async def _start_task(client: AsyncClient, run_id: str, task_id: str) -> dict[str, Any]:
    resp = await client.post(f"/api/runs/{run_id}/tasks/{task_id}/start")
    assert resp.status_code == 200, f"Failed to start task: {resp.text}"
    data = resp.json()
    assert data["success"] is True, f"start_task returned success=False: {data}"
    return data


async def _mark_checklist_done(
    client: AsyncClient, run_id: str, task_id: str, req_id: str
) -> dict[str, Any]:
    resp = await client.patch(
        f"/api/runs/{run_id}/tasks/{task_id}/checklist/{req_id}",
        json={"status": "done"},
    )
    assert resp.status_code == 200, f"Failed to update checklist: {resp.text}"
    return resp.json()


async def test_full_lifecycle_cancel_active_run(
    client_and_drain: tuple[AsyncClient, DrainFn],
) -> None:
    """Create, start, begin a task, then cancel the run."""
    client, drain = client_and_drain
    # 1. Create and start run
    run_data = await _create_run(client)
    run_id = run_data["id"]
    task_id = run_data["steps"][0]["tasks"][0]["id"]
    await _start_run(client, run_id, drain=drain)

    # 2. Start a task (put it in building state)
    await _start_task(client, run_id, task_id)

    # Verify task is building
    task_resp = await client.get(f"/api/runs/{run_id}/tasks/{task_id}")
    assert task_resp.json()["status"] == "building"

    # 3. Cancel the run
    cancel_resp = await client.post(f"/api/runs/{run_id}/cancel")
    assert cancel_resp.status_code == 202
    await drain(run_id)

    # 4. Verify via GET
    run_resp = await client.get(f"/api/runs/{run_id}")
    cancel_data = run_resp.json()
    assert cancel_data["status"] == "cancelled", "Cancelled run should be in cancelled status"
    assert cancel_data["completed_at"] is not None, "completed_at should be set on cancel"

    # 5. Verify activity includes the cancellation event
    activity_resp = await client.get(f"/api/runs/{run_id}/activity")
    assert activity_resp.status_code == 200
    event_types = [e["event_type"] for e in activity_resp.json()["events"]]
    assert "run_status_changed" in event_types


async def test_lock_manager_prevents_concurrent_task_start(
    client_and_drain: tuple[AsyncClient, DrainFn],
) -> None:
    """Verify that the lock manager is wired into the app and prevents
    a different agent from starting the same task.

    The API's start_task endpoint always uses agent_id="default", so calling
    it twice from the API will NOT trigger TaskLockedError -- instead, the
    second call fails at the transition level because the task is already
    in BUILDING status.

    To truly test that the lock manager is wired in and prevents concurrent
    access from different agents, we acquire a lock directly on the shared
    lock_manager (from app.state) with a different agent_id, then verify
    that the API's start_task call (which uses agent_id="default") returns
    409 with TaskLockedError.
    """
    client, drain = client_and_drain
    # 1. Create and start a run
    run_data = await _create_run(client)
    run_id = run_data["id"]
    task_id = run_data["steps"][0]["tasks"][0]["id"]
    await _start_run(client, run_id, drain=drain)

    # 2. Acquire the lock as a different agent (simulating another agent holding the lock)
    app = cast(FastAPI, client._transport.app)  # type: ignore[attr-defined]
    lock_manager = cast(InMemoryLockManager, app.state.lock_manager)
    from datetime import datetime, timezone

    acquired = lock_manager.acquire(task_id, "other-agent", datetime.now(timezone.utc))
    assert acquired is True, "Should be able to acquire lock as other-agent"

    # 3. Try to start the task via the API (uses agent_id="default")
    # This should fail with 409 because "other-agent" holds the lock
    resp = await client.post(f"/api/runs/{run_id}/tasks/{task_id}/start")
    assert resp.status_code == 409, (
        f"Expected 409 (TaskLockedError) when task is locked by another agent, "
        f"got {resp.status_code}: {resp.text}"
    )
    data = resp.json()
    assert data["error"] == "task_locked", (
        f"Expected error type 'task_locked', got {data.get('error')}"
    )
    assert data["task_id"] == task_id

    # 4. Release the lock and verify the API start_task now succeeds
    lock_manager.release(task_id, "other-agent")

    resp = await client.post(f"/api/runs/{run_id}/tasks/{task_id}/start")
    assert resp.status_code == 200, (
        f"Should succeed after lock is released, got {resp.status_code}: {resp.text}"
    )
    data = resp.json()
    assert data["success"] is True
    assert data["new_status"] == "building"


EMBEDDED_ROUTINE_WITH_AUTO_VERIFY: dict[str, Any] = {
    "id": "auto-verify-routine",
    "name": "Auto Verify Routine",
    "steps": [
        {
            "id": "S-01",
            "title": "Step With Auto Verify",
            "tasks": [
                {
                    "id": "T-01",
                    "title": "Task With Auto Verify",
                    "task_context": "Do something and verify it",
                    "requirements": [{"id": "R1", "desc": "It works correctly"}],
                    "auto_verify": {
                        "items": [
                            {"id": "AV1", "cmd": "echo passed", "must": True},
                        ],
                        "tail_lines": 10,
                    },
                }
            ],
        }
    ],
}
