"""Real create-route admission retains raw sealed config and rejects unsafe policy."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from tests.integration.signal_helpers import DrainFn


pytestmark = pytest.mark.graph_qualification
_COMMAND = "/usr/bin/trusted-check --batch first"


def _request(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "routine_embedded": {
            "id": "dynamic-graph-feature",
            "name": "Command policy boundary",
            "agent_interaction_contract": "decision-v1",
            "steps": [{"id": "plan", "title": "Plan", "kind": "planner"}],
        },
        "repo_name": "command-policy-repo",
        "branch": "main",
        "agent_runner_type": "cli_subprocess",
        "config": config,
    }


async def test_create_route_refuses_conflicting_aliases_then_preserves_legacy_policy(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client = _shared_app_fixture[0]
    conflict = {
        "required_batch_commands": {"first": _COMMAND},
        "evaluation_batch_commands": {"first": "other"},
    }
    response = await client.post("/api/runs", json=_request(conflict))
    assert response.status_code == 422, response.text
    assert "must agree" in response.text
    listing = await client.get("/api/runs")
    assert listing.status_code == 200
    assert listing.json() == {"runs": []}

    config = {
        "evaluation_batch_commands": {"first": _COMMAND, "future": "/usr/bin/check --batch future"}
    }
    body = _request(deepcopy(config))
    response = await client.post("/api/runs", json=body)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["config"] == {**config, "task_units": True}
    readback = await client.get(f"/api/runs/{created['id']}")
    assert readback.status_code == 200
    assert readback.json()["config"] == {**config, "task_units": True}
    assert body["config"] == config
