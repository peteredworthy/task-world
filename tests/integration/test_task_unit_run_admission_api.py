"""Run creation defaults to task units for fixed routines."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from tests.integration.signal_helpers import DrainFn

pytestmark = pytest.mark.graph_qualification

_BUILD_STEP: dict[str, Any] = {
    "id": "S-01",
    "title": "Build",
    "tasks": [{"id": "T-01", "title": "Build it"}],
}
_PLANNER_STEP: dict[str, Any] = {"id": "Plan", "title": "Plan", "kind": "planner"}


def _request(steps: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    return {
        "routine_embedded": {"id": "unit-admission", "name": "Unit admission", "steps": steps},
        "repo_name": "unit-admission-repo",
        "branch": "main",
        "agent_runner_type": "cli_subprocess",
        "config": config,
    }


async def test_create_route_refuses_task_units_on_a_routine_with_a_planner_step(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client = _shared_app_fixture[0]

    refused = await client.post(
        "/api/runs", json=_request([_BUILD_STEP, _PLANNER_STEP], {"task_units": True})
    )
    assert refused.status_code == 422, refused.text
    assert "planner steps (Plan)" in refused.text
    listing = await client.get("/api/runs")
    assert listing.json() == {"runs": []}

    legacy = await client.post("/api/runs", json=_request([_BUILD_STEP, _PLANNER_STEP], {}))
    assert legacy.status_code == 201, legacy.text
    assert not legacy.json()["config"].get("task_units")


async def test_create_route_defaults_to_task_units_on_fixed_routines(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client = _shared_app_fixture[0]
    fixed = await client.post("/api/runs", json=_request([_BUILD_STEP], {}))
    assert fixed.status_code == 201, fixed.text
    run = fixed.json()
    assert run["config"]["task_units"] is True

    readback = await client.get(f"/api/runs/{run['id']}")
    assert readback.status_code == 200, readback.text
    assert readback.json()["config"]["task_units"] is True
