"""Protocol evidence counts retained interventions, without heartbeat drift."""

from dataclasses import replace
import hashlib
import json
from typing import Any

import pytest

from orchestrator.graph import (
    LifecycleProjection,
    reduce_event,
    resolve_verification_decision_context,
)
from tests.unit.graph_test_utils import event
from tests.unit.test_verification_evidence_context import _audit_events, _verifier_context
from tests.unit.test_verification_lifecycle_history import _event


def test_protocol_history_uses_retained_authority_without_attempt_number_inference() -> None:
    context = _verifier_context(_audit_events())
    protected = resolve_verification_decision_context(
        context.graph_projection, context.node_id
    ).protected_question_context()
    history = protected["protocol_history"]
    assert history["accepted_correction_count"] == history["accepted_amendment_count"] == 0
    assert history["recorded_governance_input_count"] == history["rejected_answer_count"] == 0
    assert history["lifecycle"]["availability"] == "available"
    assert history["lifecycle"]["resume_transitions"] == 0
    assert "not future absence" in history["observer_scope"]
    changed = reduce_event(
        context.graph_projection,
        event(
            "node_state_changed",
            {
                "node_id": context.node_id,
                "new_state": "running",
                "trigger": "runtime_start_acknowledged",
            },
            position=1000,
        ),
    )
    assert (
        resolve_verification_decision_context(changed, context.node_id).protected_question_context()
        == protected
    )


def test_protocol_history_retains_operator_pause_and_resume_after_active_again() -> None:
    context = _verifier_context(_audit_events())
    before = resolve_verification_decision_context(
        context.graph_projection, context.node_id
    ).protected_question_context()
    paused = reduce_event(
        context.graph_projection, _event(1000, "pause", "active", "paused", pause_kind="operator")
    )
    resumed = reduce_event(paused, _event(1001, "resume", "paused", "active"))
    after = resolve_verification_decision_context(
        resumed, context.node_id
    ).protected_question_context()
    assert after != before
    assert after["protocol_history"]["lifecycle"]["resume_transitions"] == 1
    assert after["protocol_history"]["lifecycle"]["operator_pause_transitions"] == 1
    assert after["protocol_history"]["lifecycle"]["last_observed_position"] == 1001


def test_unretained_lifecycle_history_is_unavailable_instead_of_zero() -> None:
    context = _verifier_context(_audit_events())
    old = context.graph_projection.model_copy(
        update={"lifecycle": LifecycleProjection(run_state="active")}
    )
    context = replace(context, graph_projection=old)
    history = resolve_verification_decision_context(
        context.graph_projection, context.node_id
    ).protocol_history
    assert history["availability"] == "partial"
    assert history["lifecycle"]["availability"] == "unavailable"
    assert "resume_transitions" not in history["lifecycle"]


def test_recorded_governance_input_is_visible_only_for_the_candidate_lineage() -> None:
    context = _verifier_context(_audit_events())
    observed = reduce_event(
        context.graph_projection,
        event(
            "approval_decision_recorded",
            {
                "node_id": "worker-core",
                "decision_type": "approval",
                "decision": "approved",
                "decider": "operator",
                "record_id": "operator-approval",
            },
            position=1000,
        ),
    )
    history = resolve_verification_decision_context(observed, context.node_id).protocol_history
    assert history["recorded_governance_input_count"] == 1
    assert history["recorded_governance_inputs"][0]["source_id"] == "operator-approval"
    foreign = reduce_event(
        context.graph_projection,
        event(
            "approval_decision_recorded",
            {
                "node_id": "unrelated-worker",
                "decision_type": "approval",
                "decision": "approved",
                "decider": "operator",
                "record_id": "foreign-approval",
            },
            position=1000,
        ),
    )
    assert (
        resolve_verification_decision_context(foreign, context.node_id).protocol_history[
            "recorded_governance_input_count"
        ]
        == 0
    )


@pytest.mark.parametrize("disposition", ["revise_plan", "plan_revision", "replace_plan"])
def test_protocol_history_retains_every_amendment_spelling_and_labels_initial_replacement(
    disposition: str,
) -> None:
    context = _verifier_context(_audit_events())
    answer = {"disposition": disposition}
    payload = {
        "record_id": "accepted-operation",
        "record_kind": "graph_record",
        "record_type": "decision_answer",
        "producer_node_id": "worker-core",
        "port": "decision",
        "schema": "DecisionAnswer",
        "schema_version": 1,
        "graph_position": 1000,
        "value": {
            "interaction_contract": "decision-v1",
            "family": "batch_decision" if disposition == "revise_plan" else "correction_decision",
            "decision_request_id": "request",
            "answer_schema_id": "decision",
            "answer_schema_version": 1,
            "answer_schema_sha256": "sha256:" + "0" * 64,
            "compiler_contract_version": 1,
            "answer_sha256": "sha256:" + hashlib.sha256(json.dumps(answer).encode()).hexdigest(),
            "answer": answer,
            "consequence_patch_id": "operation-patch",
            "bound_input_record_ids": ["candidate-core-record"],
        },
    }
    state = reduce_event(
        context.graph_projection, event("output_record_accepted", payload, position=1000)
    )
    history = resolve_verification_decision_context(state, context.node_id).protocol_history
    if disposition == "replace_plan":
        assert history["preacceptance_replacement_count"] == 1
    else:
        assert history["accepted_amendment_count"] == 1
    assert history["accepted_decisions"][0]["record_id"] == "accepted-operation"


def test_controller_derived_proceed_rework_is_counted_as_correction() -> None:
    context = _verifier_context(_audit_events())
    payload = {
        "record_id": "derived-gap",
        "record_kind": "output",
        "record_type": "classified_gap",
        "producer_node_id": "worker-core",
        "producer_port": "classified_gap",
        "port": "classified_gap",
        "schema": "GapClassification",
        "schema_version": 1,
        "graph_position": 1000,
        "provenance": {
            "source": "controller_verified_amendment_rework",
            "model_answer_family": "batch_decision",
            "model_disposition": "proceed",
        },
        "value": {
            "milestone_kind": "core",
            "classification": "corrective_work_required",
            "source": "controller_verified_amendment_rework",
            "task_region_id": "batch-core",
            "attempt_number": 1,
        },
    }
    state = reduce_event(
        context.graph_projection, event("output_record_accepted", payload, position=1000)
    )
    history = resolve_verification_decision_context(state, context.node_id).protocol_history
    assert history["accepted_correction_count"] == 1
    assert history["derived_corrective_rework_record_ids"] == ["derived-gap"]


@pytest.mark.parametrize(
    "disposition",
    ["replace_plan", "plan_revision", "revise_plan", "unavailable", "foreign-producer"],
)
def test_superseding_plan_is_classified_by_exact_producing_decision(disposition: str) -> None:
    context = _verifier_context(_audit_events())
    state = context.graph_projection
    position = 999

    def append(kind: str, payload: dict[str, Any]) -> None:
        nonlocal state, position
        position += 1
        if kind == "output_record_accepted":
            payload = {**payload, "graph_position": position}
        state = reduce_event(
            state, event(kind, payload, position=position), enforce_relationships=True
        )

    append("node_created", {"node_id": "planner-node", "kind": "planner"})
    append(
        "output_record_accepted",
        {
            "record_id": "prior-plan",
            "record_kind": "graph_record",
            "record_type": "semantic_artifact",
            "producer_node_id": "planner-node",
            "port": "semantic_artifact",
            "schema": "SemanticArtifact",
            "value": {
                "semantic_role": "implementation_plan",
                "schema_id": "plan",
                "schema_version": 1,
                "content": {"summary": "original plan"},
                "authority_status": "accepted",
            },
        },
    )
    append(
        "edge_created",
        {
            "edge_id": "prior-plan-to-worker",
            "from_node_id": "planner-node",
            "from_port": "semantic_artifact",
            "to_node_id": "worker-core",
            "to_port": "semantic_artifact",
            "required": True,
        },
    )
    append(
        "input_bound",
        {
            "edge_id": "prior-plan-to-worker",
            "to_node_id": "worker-core",
            "to_port": "semantic_artifact",
            "record_ids": ["prior-plan"],
            "bound_at_position": position + 1,
            "record_bound_positions": {"prior-plan": 1001},
        },
    )
    append(
        "output_record_accepted",
        {
            "record_id": "superseding-plan",
            "record_kind": "graph_record",
            "record_type": "semantic_artifact",
            "producer_node_id": "planner-node",
            "port": "semantic_artifact",
            "schema": "SemanticArtifact",
            "value": {
                "semantic_role": "implementation_plan",
                "schema_id": "plan",
                "schema_version": 1,
                "content": {"summary": "full proposed replacement"},
                "authority_status": "accepted",
                "supersedes_record_id": "prior-plan",
            },
        },
    )
    producer = "planner-node"
    if disposition == "foreign-producer":
        # A decision by another producer must not attribute this plan.
        producer = "other-planner"
        append("node_created", {"node_id": producer, "kind": "planner"})
    if disposition != "unavailable":
        decision = {
            "disposition": "revise_plan" if disposition == "foreign-producer" else disposition
        }
        append(
            "output_record_accepted",
            {
                "record_id": "accepted-operation",
                "record_kind": "graph_record",
                "record_type": "decision_answer",
                "producer_node_id": producer,
                "port": "decision",
                "schema": "DecisionAnswer",
                "schema_version": 1,
                "value": {
                    "interaction_contract": "decision-v1",
                    "family": "batch_decision"
                    if decision["disposition"] == "revise_plan"
                    else "correction_decision",
                    "decision_request_id": "request",
                    "answer_schema_id": "decision",
                    "answer_schema_version": 1,
                    "answer_schema_sha256": "sha256:" + "0" * 64,
                    "compiler_contract_version": 1,
                    "answer_sha256": "sha256:"
                    + hashlib.sha256(json.dumps(decision).encode()).hexdigest(),
                    "answer": decision,
                    "consequence_patch_id": "operation-patch",
                    "bound_input_record_ids": ["candidate-core-record"],
                },
            },
        )
    history = resolve_verification_decision_context(state, context.node_id).protocol_history
    assert history["superseding_plan_record_ids"] == ["superseding-plan"]
    if disposition == "replace_plan":
        assert history["accepted_amendment_count"] == 0
        assert history["preacceptance_replacement_count"] == 1
        assert history["unattributed_superseding_plan_count"] == 0
    elif disposition in {"unavailable", "foreign-producer"}:
        assert history["accepted_amendment_count"] is None
        assert history["unattributed_superseding_plan_record_ids"] == ["superseding-plan"]
        if disposition == "unavailable":
            assert history["accepted_decisions"] == []
        else:
            assert [row["producer_node_id"] for row in history["accepted_decisions"]] == [
                "other-planner"
            ]
    else:
        assert history["accepted_amendment_count"] == 1
        assert history["unattributed_superseding_plan_count"] == 0
        assert history["accepted_decisions"][0]["producer_node_id"] == "planner-node"
