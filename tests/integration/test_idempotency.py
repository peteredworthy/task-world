"""Integration tests for idempotency of key activity boundary endpoints.

Duplicate API calls to submit and cancel must be safe no-ops.
"""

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
    transport = InMemorySignalTransport()
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    app.state.signal_transport = transport
    await init_db(app.state.engine)
    asgi = ASGITransport(app=app)  # type: ignore[arg-type]
    drain = make_drain_fn(app, transport)
    async with AsyncClient(transport=asgi, base_url="http://test") as c:
        yield c, drain
    await app.state.engine.dispose()


# ---------------------------------------------------------------------------
# Helpers (minimal, shared with lifecycle tests)
# ---------------------------------------------------------------------------


async def _create_and_start_run(client: AsyncClient, drain: DrainFn) -> tuple[str, str]:
    """Create a run, start it, return (run_id, task_id)."""
    resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "routine_id": "simple-routine",
            "repo_name": "proj-1",
            "branch": "main",
        },
    )
    assert resp.status_code == 201
    run_data = resp.json()
    run_id = run_data["id"]
    task_id = run_data["steps"][0]["tasks"][0]["id"]

    start = await client.post(f"/api/runs/{run_id}/start")
    assert start.status_code == 202
    await drain(run_id)
    return run_id, task_id


# ---------------------------------------------------------------------------
# Idempotent cancel
# ---------------------------------------------------------------------------


async def test_cancel_twice(
    client_and_drain: tuple[AsyncClient, DrainFn],
) -> None:
    """Cancelling an already-cancelled run must return success without error."""
    client, drain = client_and_drain
    run_id, _ = await _create_and_start_run(client, drain)

    # First cancel: run moves ACTIVE -> FAILED
    resp = await client.post(f"/api/runs/{run_id}/cancel")
    assert resp.status_code == 202, f"First cancel should succeed: {resp.text}"
    await drain(run_id)
    run = (await client.get(f"/api/runs/{run_id}")).json()
    assert run["status"] == "cancelled", "Run should be cancelled after cancel"

    # Second cancel: must also succeed (HTTP 202), no error, run stays failed
    resp = await client.post(f"/api/runs/{run_id}/cancel")
    assert resp.status_code == 202, (
        f"Second cancel should return 202, got {resp.status_code}: {resp.text}"
    )
    await drain(run_id)
    run = (await client.get(f"/api/runs/{run_id}")).json()
    assert run["status"] == "cancelled", "Run must remain cancelled after duplicate cancel"
    assert run["id"] == run_id, "Response must refer to the same run"
