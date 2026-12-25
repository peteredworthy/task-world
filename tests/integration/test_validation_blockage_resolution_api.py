"""Operator answers to a check that its environment blocked, through the API."""

from pathlib import Path
from typing import Any

from httpx import AsyncClient

from orchestrator.graph import EventEnvelope
from orchestrator.graph_runtime import GraphEventStore
from tests.integration.signal_helpers import DrainFn
from tests.unit.graph_projection_behavior_cases import behavior_cases, event


async def test_blocked_execution_is_resolved_once_for_the_exact_identity(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, _, _, _, app = _shared_app_fixture
    blocked = next(
        case
        for case in behavior_cases()
        if case.event_type == "validation_environment_blockage_resolution_requested"
    )
    run_id = blocked.event.run_id

    async def record(*events: EventEnvelope) -> None:
        async with app.state.session_factory() as session:
            store = GraphEventStore(session)
            await store.append_events(run_id, await store.current_position(run_id), list(events))
            await session.commit()

    await record(*blocked.prefix)
    action = "graph/runtime-health/resolve-validation-environment-blockage"
    identity = {
        key: blocked.event.payload[key]
        for key in ("node_id", "execution_id", "recovery_id", "snapshot_selection")
    }

    async def resolve(behind: int = 0, **changes: Any) -> tuple[int, dict[str, Any]]:
        """Answer from the position the operator last saw, ``behind`` the current one."""
        async with app.state.session_factory() as session:
            position = await GraphEventStore(session).current_position(run_id)
        response = await client.post(
            f"/api/runs/{run_id}/{action}",
            json={"expected_graph_position": position - behind, **identity, **changes},
        )
        return response.status_code, response.json()

    unknown = await client.post(
        f"/api/runs/unknown/{action}",
        json={"expected_graph_position": 1, **identity},
    )
    assert unknown.status_code == 404
    # The blocked execution still owns its node.
    assert (await resolve())[0] == 409
    await record(event("lease_released", {"lease_id": "lease-1", "generation": 1}, 0))

    assert (await resolve(behind=1))[0] == 409
    for changes in (
        {"execution_id": "another-execution"},
        {"recovery_id": "another-recovery"},
        {"node_id": "another-node"},
    ):
        assert (await resolve(**changes))[0] == 409

    status, accepted = await resolve()
    assert status == 200, accepted
    assert (accepted["run_id"], accepted["status"]) == (run_id, "restoration_pending")
    assert (await resolve())[0] == 409
    assert (await resolve(snapshot_selection="baseline"))[0] == 409
