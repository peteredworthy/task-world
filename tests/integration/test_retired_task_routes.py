"""Retired task-phase HTTP routes are absent from the graph API."""

from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app


async def test_legacy_task_phase_routes_are_absent() -> None:
    app = create_app(db_path=":memory:")
    prefix = "/api/runs/{run_id}/tasks/{task_id}"
    retired_paths = {
        prefix,
        f"{prefix}/start",
        f"{prefix}/complete-recovery",
        f"{prefix}/retry",
        f"{prefix}/checklist/{{req_id}}",
        f"{prefix}/checklist/{{req_id}}/grade",
        f"{prefix}/attempts/{{attempt_num}}/logs",
        f"{prefix}/escalate",
        f"{prefix}/approve",
        f"{prefix}/reject",
    }
    registered = {getattr(route, "path", "") for route in app.routes}
    assert retired_paths.isdisjoint(registered)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in retired_paths:
            request_path = (
                path.replace("{run_id}", "missing")
                .replace("{task_id}", "missing")
                .replace("{req_id}", "R1")
                .replace("{attempt_num}", "1")
            )
            response = await client.get(request_path)
            assert response.status_code == 404
    await app.state.engine.dispose()
