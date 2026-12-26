"""Repeated repair of a rejected initial decision-v1 plan."""

from __future__ import annotations

from orchestrator.graph import (
    node_payload_view,
    node_states_view,
    resolve_correction_decision_context,
)
from tests.unit.decision_plan_harness import DecisionRun, planned_batch


def test_initial_plan_recovers_through_a_verified_second_repair() -> None:
    run = DecisionRun().start().propose_plan(planned_batch())
    first_successor = run.node("successor_planning", "planner")
    first_verifier = run.node("plan_verification", "verifier")
    run.verify(first_verifier, "F")
    assert run.record(first_verifier, "verification_report").outcome == "failed"
    # A rejected plan releases nothing.
    assert node_states_view(run.projection)[first_successor] == "planned"

    repair = verifier = ""
    for number, grade in ((1, "F"), (2, "A")):
        repair = run.node("gap_planning", "planner")
        context = resolve_correction_decision_context(run.projection, repair)
        plan = context.plan.model_dump(mode="json", exclude_none=True)
        plan["batches"][0]["key"] = f"repair-{number}"
        run.answer(
            repair,
            {"disposition": "replace_plan", "reason": f"Repair {number}.", "plan": plan},
        )
        verifier = run.node("plan_verification", "verifier")
        payload = node_payload_view(run.projection, verifier)
        assert payload is not None
        # Every replacement is still held to what the brief asked discovery to find.
        assert context.initial_discovery_acceptance and context.initial_discovery_rubric
        assert set(context.initial_discovery_acceptance) <= set(payload["acceptance"])
        assert set(context.initial_discovery_rubric) <= set(payload["rubric"])
        run.verify(verifier, grade)

    assert run.record(verifier, "verification_report").outcome == "passed"
    final_plan = run.record(repair, "semantic_artifact")
    (successor,) = (
        node_id
        for node_id in run.nodes("successor_planning", "planner")
        if (node_payload_view(run.projection, node_id) or {}).get(
            "accepted_plan_amendment_record_id"
        )
        == final_plan.record_id
    )
    run.release_batch(successor)
    worker = node_payload_view(run.projection, run.node("effectful_batch", "worker"))
    assert worker is not None
    assert worker["declared_batch_id"] == "repair-2"
    assert node_states_view(run.projection)[first_successor] == "planned"
