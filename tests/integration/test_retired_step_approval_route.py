"""The retired step approval endpoint stays absent from the HTTP surface."""

from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute
from httpx import AsyncClient

from tests.integration.signal_helpers import DrainFn


async def test_step_approval_route_is_absent(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, _, _, _, app = _shared_app_fixture
    assert not any(
        isinstance(route, APIRoute) and route.path == "/api/runs/{run_id}/steps/{step_id}/approve"
        for route in app.routes
    )
    response = await client.post(
        "/api/runs/retired-run/steps/retired-step/approve",
        json={"approved_by": "user@example.com", "comment": "Approved"},
    )
    assert response.status_code == 404
