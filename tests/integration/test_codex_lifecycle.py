"""Codex Server run creation, start, and deterministic recovery API tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
        spawn_agents=False,
    )
    app.state.codex_models_fn = lambda: []
    await init_db(app.state.engine)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_codex_run(
    client: AsyncClient,
    agent_runner_type: str = "codex_server",
    agent_runner_config: dict[str, Any] | None = None,
    repo_name: str = "proj-codex",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "routine_id": "simple-routine",
        "repo_name": repo_name,
        "branch": "main",
        "execution_mode": "graph",
        "agent_runner_type": agent_runner_type,
    }
    if agent_runner_config:
        body["agent_runner_config"] = agent_runner_config
    resp = await client.post("/api/runs", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ===========================================================================
# codex_server lifecycle
# ===========================================================================


async def test_codex_server_lifecycle_create(client: AsyncClient) -> None:
    """codex_server run is created in DRAFT status."""
    data = await _create_codex_run(client, "codex_server")
    assert data["agent_runner_type"] == "codex_server"
    assert data["status"] == "draft"
