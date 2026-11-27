"""Pure adversarial authority checks over normalized canonical projection data."""

from __future__ import annotations

import json
import base64
import zlib
from pathlib import Path

import pytest

from orchestrator.graph import (
    GraphProjection,
    compile_correction_decision,
    resolve_batch_decision_context,
    reduce_event,
    task_states_view,
)
from tests.unit.graph_test_utils import event


pytestmark = pytest.mark.graph_qualification
FIXTURES = Path(__file__).parents[1] / "fixtures/graph"


def _state(key: str):
    fixture = json.loads((FIXTURES / "amendment_rework_projection.json").read_text())
    return json.loads(zlib.decompress(base64.b64decode(fixture["states_zlib_base64"])))[key]


@pytest.mark.parametrize(
    "mutation", ["none", "forged_source", "stale_plan", "unverified", "old_owner"]
)
def test_verified_amendment_rework_requires_exact_controller_lineage_fresh_pass_and_no_old_owner(
    mutation: str,
) -> None:
    fixture = json.loads((FIXTURES / "amendment_dispatch_d19bb908.json").read_text())
    state = _state("verified_rework")
    successor = state["nodes"][fixture["amendment_successor_node_id"]]["spec"]["dispatch_payload"]
    if mutation == "stale_plan":
        successor["accepted_plan_amendment_record_id"] = "stale-plan"
    elif mutation == "forged_source":
        state["records"]["by_id"][successor["accepted_plan_amendment_record_id"]]["value"][
            "provenance"
        ]["source"] = "agent_submit"
    elif mutation == "unverified":
        report = next(
            record
            for record in state["records"]["by_id"].values()
            if record.get("graph_position") == 346
        )
        report["outcome"] = "failed"
        report["value"]["outcome"] = "failed"
    elif mutation == "old_owner":
        lease = next(
            lease
            for lease in state["execution"]["leases"].values()
            if lease["node_id"].startswith("worker-batch-")
        )
        lease["state"] = "active"
    projection = GraphProjection.model_validate(state, context={"canonical_checkpoint": True})
    if mutation == "none":
        resolved = resolve_batch_decision_context(
            projection, fixture["amendment_successor_node_id"]
        )
        assert resolved.rework_failure is not None
    else:
        with pytest.raises(ValueError):
            resolve_batch_decision_context(projection, fixture["amendment_successor_node_id"])


@pytest.mark.parametrize("field", ["declared_batch_id", "task_region_id"])
def test_semantic_failure_cannot_borrow_passed_check_from_foreign_batch_or_region(
    field: str,
) -> None:
    fixture = json.loads((FIXTURES / "amendment_dispatch_d19bb908.json").read_text())
    state = _state("pre_correction")
    for node in state["nodes"].values():
        payload = node["spec"]["dispatch_payload"]
        if payload.get("kind") == "check" and payload.get("role") == "batch_check":
            payload[field] = "foreign"
            if field == "task_region_id":
                node["spec"][field] = "foreign"
    projection = GraphProjection.model_validate(state, context={"canonical_checkpoint": True})
    with pytest.raises(ValueError, match="exact acceptance/check evidence"):
        compile_correction_decision(
            projection,
            node_id=fixture["gap_node_id"],
            decision_request_id="foreign-check",
            base_graph_position=281,
            answer=fixture["corrective_answer"],
        )


@pytest.mark.parametrize(
    "mutation",
    ["none", "ordinary_planner", "forged_classification", "recovery_mismatch", "no_candidate"],
)
def test_only_accepted_exact_derived_rework_closes_completed_proceed_region(mutation: str) -> None:
    state = _state("post_rework")
    records = state["records"]["by_id"]
    gap = next(
        record
        for record in records.values()
        if record["record_type"] == "classified_gap"
        and record["value"]["source"] == "controller_verified_amendment_rework"
    )
    planner_id = gap["producer_node_id"]
    planner = state["nodes"][planner_id]["spec"]["dispatch_payload"]
    if mutation == "ordinary_planner":
        planner.pop("accepted_plan_amendment_record_id")
    elif mutation == "forged_classification":
        gap["value"]["source"] = "agent_submit"
        gap["provenance"]["source"] = "agent_submit"
    elif mutation == "recovery_mismatch":
        planner["recovery_of_record_id"] = "foreign-failure"
    elif mutation == "no_candidate":
        candidate_id = next(key for key in records if key.startswith("candidate-corrective-"))
        records.pop(candidate_id)
    projection = GraphProjection.model_validate(state, context={"canonical_checkpoint": True})
    refreshed = reduce_event(
        projection,
        event(
            "node_state_changed",
            {"node_id": planner_id, "new_state": "completed"},
            position=1000,
        ),
    )
    region_id = planner["task_region_id"]
    assert task_states_view(refreshed)[region_id] == (
        "accepted" if mutation == "none" else "pending"
    )
