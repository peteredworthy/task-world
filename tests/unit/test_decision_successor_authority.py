"""Ordinary and corrective successors share exact selected-plan authority."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from orchestrator.graph import (
    node_payload_view,
    output_record_payloads_view,
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command,
    compile_batch_decision,
    build_projection,
    compile_reliable_plan_region_ops,
    resolve_batch_decision_context,
)
from tests.unit.test_successor_amendment_decision import _two_batch_events
from tests.unit.graph_test_utils import event as graph_event


@pytest.mark.parametrize(
    "authority", ["foreign_plan", "foreign_verifier", "wrong_next_scope", "wrong_next_requirement"]
)
def test_successor_constructor_rejects_authority_outside_exact_selected_plan(
    authority: str,
) -> None:
    projection = build_projection(_two_batch_events(disjoint_requirements=True))
    context = resolve_batch_decision_context(projection, "planner-plan")
    batch = context.selected_batch
    next_batch = context.accepted_plan.batches[1]
    kwargs: dict[str, Any] = {
        "trusted_plan_record_id": context.plan_record_id,
        "trusted_plan_verification_record_id": context.plan_verification_record_id,
        "trusted_requirement_record_ids": context.requirement_record_ids,
        "next_scope": next_batch.key,
        "next_requirement_ids": [
            context.plan_requirement_aliases[a] for a in next_batch.requirements
        ],
        "trusted_next_requirement_record_ids": tuple(
            context.plan_requirement_record_ids[a] for a in next_batch.requirements
        ),
    }
    args = {
        "operation_key": "exact-successor-negative",
        "scope": batch.key,
        "objective": batch.objective,
        "requirement_ids": [context.requirement_aliases[a] for a in batch.requirements],
        "dependencies": list(batch.depends_on),
        "acceptance": list(batch.acceptance),
        "checks": [check.model_dump(mode="json", exclude_none=True) for check in batch.checks],
        "rubric": list(batch.review_points) or list(batch.acceptance),
    }
    valid = compile_reliable_plan_region_ops(
        args,
        projection=projection,
        proposed_by_node_id="planner-plan",
        patch_id="exact-successor-positive",
        **kwargs,
    )
    assert any(
        op.get("op") == "create_edge"
        and op.get("to_port") == "requirement_1"
        and op.get("accepted_record_selector", {}).get("record_id") == "requirement-record-2"
        for op in valid
    )
    if authority == "foreign_plan":
        kwargs["trusted_plan_record_id"] = "unbound-foreign-plan"
    elif authority == "foreign_verifier":
        kwargs["trusted_plan_verification_record_id"] = "unbound-foreign-verifier"
    elif authority == "wrong_next_scope":
        kwargs["next_scope"] = batch.key
    else:
        kwargs["next_requirement_ids"] = ["req-1"]
        kwargs["trusted_next_requirement_record_ids"] = ("requirement-record-1",)
    with pytest.raises(ValueError):
        compile_reliable_plan_region_ops(
            args,
            projection=projection,
            proposed_by_node_id="planner-plan",
            patch_id="exact-successor-negative",
            **kwargs,
        )


@pytest.mark.parametrize(
    "mutation", ["none", "foreign_verifier", "wrong_scope", "extra_authority_edge"]
)
def test_successor_patch_admission_rejects_foreign_or_extra_authority(mutation: str) -> None:
    projection = build_projection(_two_batch_events(disjoint_requirements=True))
    compiled = compile_batch_decision(
        projection,
        node_id="planner-plan",
        decision_request_id="authority-admission",
        base_graph_position=99,
        answer={
            "disposition": "proceed",
            "implementation_notes": "Implement the current batch only.",
        },
    )
    ops = deepcopy(list(compiled.ops))
    successor = next(
        op["node"]
        for op in ops
        if op.get("op") == "create_node"
        and op["node"].get("semantic_stage") == "successor_planning"
    )
    verifier_edge = next(
        op
        for op in ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == successor["node_id"]
        and op["to_port"] == "plan_verification_report"
    )
    if mutation == "foreign_verifier":
        verifier_edge["accepted_record_selector"]["record_id"] = "foreign-verifier"
    elif mutation == "wrong_scope":
        successor["scope"] = "core"
    elif mutation == "extra_authority_edge":
        extra = deepcopy(verifier_edge)
        extra["edge_id"] += "-extra"
        ops.append(extra)
    result = apply_command(
        projection,
        [],
        "submit_patch",
        {"patch_id": compiled.patch_id, "base_graph_position": 99, "ops": ops},
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=99,
            proposed_by_node_id="planner-plan",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert result[0].event_type == (
        "graph_patch_accepted" if mutation == "none" else "graph_patch_rejected"
    ), result


def test_successor_keeps_causal_plan_when_another_verified_lineage_exists() -> None:
    events = _two_batch_events(disjoint_requirements=True)
    original = build_projection(events)
    context = resolve_batch_decision_context(original, "planner-plan")
    records = output_record_payloads_view(original)
    plan = records[context.plan_record_id]
    report = records[context.plan_verification_record_id]
    foreign_plan = "parallel-plan"
    foreign_verifier = "parallel-plan-verifier"
    foreign_producer = "parallel-plan-producer"
    position = max(event.position for event in events)

    def append(kind: str, payload: dict[str, Any]) -> None:
        nonlocal position
        position += 1
        events.append(graph_event(kind, payload, position=position))

    for source, target in (
        (plan.producer_node_id, foreign_producer),
        (report.producer_node_id, foreign_verifier),
    ):
        node = deepcopy(node_payload_view(original, source))
        assert node is not None
        node["node_id"] = target
        append("node_created", node)
    raw_plan = plan.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw_plan.update(record_id=foreign_plan, producer_node_id=foreign_producer)
    append("output_record_accepted", raw_plan)
    edge = {
        "edge_id": "parallel-plan-input",
        "from_node_id": foreign_producer,
        "from_port": "semantic_artifact",
        "to_node_id": foreign_verifier,
        "to_port": "semantic_artifact",
        "required": True,
        "dependency_type": "input_binding",
        "accepted_record_selector": {"record_type": "semantic_artifact", "record_id": foreign_plan},
    }
    append("edge_created", edge)
    append(
        "input_bound",
        {
            "edge_id": edge["edge_id"],
            "to_node_id": foreign_verifier,
            "to_port": "semantic_artifact",
            "record_ids": [foreign_plan],
            "bound_at_position": position + 1,
        },
    )
    raw_report = json.loads(
        json.dumps(report.model_dump(mode="json", by_alias=True, exclude_none=True)).replace(
            context.plan_record_id, foreign_plan
        )
    )
    raw_report.update(record_id="parallel-plan-passed", producer_node_id=foreign_verifier)
    append("output_record_accepted", raw_report)
    projection = build_projection(events)
    assert foreign_plan in output_record_payloads_view(projection)
    assert (
        output_record_payloads_view(projection)["parallel-plan-passed"].record_type
        == "verification_report"
    )
    compiled = compile_batch_decision(
        projection,
        node_id="planner-plan",
        decision_request_id="parallel-authority",
        base_graph_position=position,
        answer={
            "disposition": "proceed",
            "implementation_notes": "Implement the selected plan only.",
        },
    )
    successor = next(
        op["node"]
        for op in compiled.ops
        if op.get("op") == "create_node"
        and op["node"].get("semantic_stage") == "successor_planning"
    )
    plan_edge = next(
        op
        for op in compiled.ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == successor["node_id"]
        and op["to_port"] == "semantic_artifact"
    )
    assert plan_edge["accepted_record_selector"]["record_id"] == context.plan_record_id
    result = apply_command(
        projection,
        [],
        "submit_patch",
        {"patch_id": compiled.patch_id, "base_graph_position": position, "ops": list(compiled.ops)},
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=position,
            proposed_by_node_id="planner-plan",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert result[0].event_type == "graph_patch_accepted", result
