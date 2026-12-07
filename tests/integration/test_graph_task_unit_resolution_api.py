"""An exhausted task unit is offered to the operator and resolved over HTTP."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from orchestrator.graph import FakeClock, SequentialIdGenerator, task_units_view
from orchestrator.graph_runtime import GraphController, seed_run
from orchestrator.state.factory import create_run_from_routine

from tests.run_metadata_fixtures import persist_run_fixture
from tests.unit.graph_task_unit_harness import Verdict, member_delivery_payload, unit_routine

RUN_ID = "unit-resolution-api"
WORKER = "worker-s-01-t-01"
VERIFIER = "verifier-s-01-t-01"
CHECK = "check-s-01-t-01-auto_verify-lint"
ESCALATION = "escalate-worker-s-01-t-01"


async def _exhaust_first_unit(app: Any) -> str:
    """Drive a one-revision unit to exhaustion through the controller.

    The unit's escalation planner declines first, so the operator decides.
    """
    session_factory = app.state.session_factory
    clock, ids = FakeClock(), SequentialIdGenerator()
    routine = unit_routine(steps=2, revision_budget=1)
    seed = await seed_run(
        session_factory, routine, run_id=RUN_ID, clock=clock, id_gen=ids, task_units=True
    )
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    position = seed.projection_position
    for command in ("accept_run", "start"):
        position = (await controller.handle_command(RUN_ID, position, command)).projection_position

    async def lease_all() -> dict[str, dict[str, Any]]:
        nonlocal position
        tick = await controller.handle_command(
            RUN_ID, position, "schedule_tick", {"max_grants": 10, "lease_seconds": 600}
        )
        position = tick.projection_position
        leases: dict[str, dict[str, Any]] = {}
        for event in tick.events:
            if event.event_type != "lease_granted":
                continue
            lease = dict(event.payload)
            acked = await controller.handle_command(
                RUN_ID,
                position,
                "acknowledge_start",
                {
                    "node_id": lease["node_id"],
                    "lease_id": lease["lease_id"],
                    "lease_generation": lease["generation"],
                    "execution_id": lease["execution_id"],
                },
            )
            position = acked.projection_position
            leases[str(lease["node_id"])] = lease
        return leases

    async def deliver(node_id: str, lease: dict[str, Any], verdict: Verdict, sequence: int) -> None:
        nonlocal position
        payload = member_delivery_payload(
            await controller.read_projection(RUN_ID),
            node_id,
            lease,
            verdict=verdict,
            sequence=sequence,
            observed_graph_position=position,
        )
        result = await controller.handle_command(RUN_ID, position, "submit_callback", payload)
        position = result.projection_position

    leases = await lease_all()
    await deliver(WORKER, leases[WORKER], "pass", 1)
    leases = await lease_all()
    await deliver(CHECK, leases[CHECK], "fail", 2)
    await deliver(VERIFIER, leases[VERIFIER], "fail", 3)
    leases = await lease_all()
    await deliver(ESCALATION, leases[ESCALATION], "fail", 4)

    run = create_run_from_routine(routine, repo_name="unit-resolution-repo", source_branch="main")
    run.id = RUN_ID
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    units = task_units_view(await controller.read_projection(RUN_ID))
    (unit_id,) = [unit_id for unit_id, facts in units.items() if facts.unit.status == "exhausted"]
    return unit_id


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_an_exhausted_unit_is_offered_to_the_operator_and_extended(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    unit_id = await _exhaust_first_unit(app)

    run = (await client.get(f"/api/runs/{RUN_ID}")).json()
    assert run["pending_action_type"] == "task_unit_exhausted"
    step = next(step for step in run["steps"] if step["id"] == "S-01")
    task = step["tasks"][0]
    assert task["pending_action_type"] == "task_unit_exhausted"
    assert (task["status"], task["current_attempt"], task["max_attempts"]) == (
        "pending_user_action",
        1,
        1,
    )
    assert task["graph_disposition"] == "exhausted"
    pending = (await client.get(f"/api/runs/{RUN_ID}/pending-actions")).json()
    action = next(item for item in pending if item["action_type"] == "task_unit_exhausted")
    assert action["details"]["unit_id"] == unit_id
    assert action["details"]["actions"] == ["extend", "accept", "cancel"]
    assert any("REQ-1 C" in finding for finding in action["details"]["findings"])
    assert any("check" in finding for finding in action["details"]["findings"])

    response = await client.post(
        f"/api/runs/{RUN_ID}/graph/units/{unit_id}/resolution",
        json={"action": "extend", "budget_extension": 2, "guidance": "Fix lint first."},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["action"], body["resumed"]) == ("extend", False)
    assert "task_revision_directive_applied" in [event["event_type"] for event in body["events"]]
    async with app.state.session_factory() as session:
        from orchestrator.graph_runtime import GraphEventStore

        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(RUN_ID)
    unit = task_units_view(projection)[unit_id].unit
    assert (unit.status, unit.revision, unit.revision_budget) == ("open", 2, 3)
    assert unit.directives[0].guidance == "Fix lint first."
    run = (await client.get(f"/api/runs/{RUN_ID}")).json()
    assert run["pending_action_type"] is None
    task = next(step for step in run["steps"] if step["id"] == "S-01")["tasks"][0]
    # The region still reads needs_revision; the unit is revising, 2 of 3.
    assert task["graph_state"] == "needs_revision"
    assert (task["status"], task["current_attempt"], task["max_attempts"]) == ("building", 2, 3)
    assert task["graph_disposition"] == "revising"
    assert [attempt["outcome"] for attempt in task["attempts_summary"]] == ["revision_needed"]


@pytest.mark.asyncio
async def test_unit_resolution_refuses_invalid_and_out_of_turn_requests(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    unit_id = await _exhaust_first_unit(app)
    url = f"/api/runs/{RUN_ID}/graph/units/{unit_id}/resolution"

    missing_budget = await client.post(url, json={"action": "extend"})
    assert missing_budget.status_code == 422

    accepted = await client.post(url, json={"action": "accept", "reason": "lint is wrong"})
    assert accepted.status_code == 200, accepted.text

    again = await client.post(url, json={"action": "accept"})
    assert again.status_code == 409
    assert "not exhausted" in again.json()["detail"]
