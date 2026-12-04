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


async def test_create_route_accepts_task_units_on_a_routine_with_a_planner_step(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client = _shared_app_fixture[0]

    for config, expected in [
        ({}, True),
        ({"task_units": True}, True),
        ({"task_units": False}, False),
    ]:
        response = await client.post(
            "/api/runs", json=_request([_BUILD_STEP, _PLANNER_STEP], config)
        )
        assert response.status_code == 201, response.text
        assert response.json()["config"]["task_units"] is expected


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
