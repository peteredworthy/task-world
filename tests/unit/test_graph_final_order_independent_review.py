"""Independent accepted-patch checks for unrelated semantic artifacts."""

import copy

import pytest

from orchestrator.graph import accepted_declared_batch_ids, build_projection
from tests.unit.graph_test_utils import event
from tests.unit.test_graph_final_acceptance_order import (
    _final_horizon_fixture,
    _submit,
    _without_reliable_plan_skeleton,
)
from tests.unit.test_reliable_plan_region_constructor import _plan_record


@pytest.mark.graph_qualification
def test_generic_final_obligation_accepts_a_selected_non_batch_artifact() -> None:
    events, _operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    for index, item in enumerate(events):
        if item.event_type != "output_record_accepted":
            continue
        payload = copy.deepcopy(item.payload)
        if payload.get("record_id") == "schema-plan-v1":
            payload["value"]["json_schema"] = {
                "type": "object",
                "required": ["summary"],
                "properties": {"summary": {"type": "string"}},
            }
        elif payload.get("record_id") == "accepted-plan":
            payload["value"]["content"] = {"summary": "A non-batch proposal"}
        else:
            continue
        events[index] = item.model_copy(update={"payload": payload})

    # This checked semantic schema intentionally declares no batch contract.
    assert accepted_declared_batch_ids(build_projection(events)) == set()
    operations = [
        {
            "op": "create_node",
            "node": {
                "node_id": "independent-final-check",
                "kind": "check",
                "role": "acceptance_gate",
                "state": "planned",
                "semantic_stage": "final_acceptance",
                "command_definition": {"argv": ["true"]},
            },
        }
    ]
    emitted = _submit(events, operations)
    assert any(item.event_type == "graph_patch_accepted" for item in emitted), [
        item.payload.get("reason") for item in emitted
    ]


@pytest.mark.graph_qualification
def test_generic_planner_can_bind_unrelated_semantic_context_with_one_accepted_plan() -> None:
    events, operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    context = copy.deepcopy(_plan_record())
    context["record_id"] = "research-brief"
    context["producer_node_id"] = "research-worker"
    context["value"]["semantic_role"] = "research_brief"
    context["value"]["schema_id"] = "research-brief-v1"
    context["value"]["content"] = {"summary": "Independent background"}
    position = max(item.position for item in events)
    events.extend(
        [
            event(
                "node_created",
                {
                    "node_id": "research-worker",
                    "kind": "worker",
                    "role": "discovery",
                    "state": "completed",
                },
                position=position + 1,
            ),
            event("output_record_accepted", context, position=position + 2),
            event(
                "edge_created",
                {
                    "edge_id": "research-to-planner",
                    "from_node_id": "research-worker",
                    "from_port": "semantic_artifact",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "required": True,
                },
                position=position + 3,
            ),
            event(
                "input_bound",
                {
                    "edge_id": "research-to-planner",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "record_ids": ["research-brief"],
                },
                position=position + 4,
            ),
        ]
    )
    emitted = _submit(events, operations)
    assert any(item.event_type == "graph_patch_accepted" for item in emitted), [
        item.payload.get("reason") for item in emitted
    ]


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    "case",
    ["missing-order", "ordered", "unrelated-verifier", "wildcard", "optional", "unrelated-node"],
)
def test_later_batch_edge_cannot_attach_without_order_authority(case: str) -> None:
    events, _operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    schema = copy.deepcopy(
        next(item.payload for item in events if item.payload.get("record_id") == "schema-plan-v1")
    )
    schema["record_id"] = "non-batch-schema"
    schema["value"]["schema_id"] = "non-batch-plan"
    schema["value"]["json_schema"] = {
        "type": "object",
        "required": ["summary"],
        "properties": {"summary": {"type": "string"}},
    }
    plan = copy.deepcopy(_plan_record())
    plan["record_id"] = "non-batch-plan"
    plan["producer_node_id"] = "non-batch-worker"
    plan["value"]["schema_id"] = "non-batch-plan"
    plan["value"]["content"] = {"summary": "Independent non-batch work"}
    position = max(item.position for item in events)
    payloads = [
        ("output_record_accepted", schema),
        ("node_created", {"node_id": "non-batch-worker", "kind": "worker", "state": "completed"}),
        (
            "node_created",
            {
                "node_id": "non-batch-verifier",
                "kind": "verifier",
                "role": "verifier",
                "semantic_stage": "plan_verification",
                "state": "completed",
            },
        ),
        ("output_record_accepted", plan),
        *[
            (
                "edge_created",
                {
                    "edge_id": f"non-batch-to-{target}",
                    "from_node_id": "non-batch-worker",
                    "from_port": "semantic_artifact",
                    "to_node_id": target,
                    "to_port": "semantic_artifact",
                    "required": True,
                },
            )
            for target in ("non-batch-verifier", "planner-1")
        ],
        *[
            (
                "input_bound",
                {
                    "edge_id": f"non-batch-to-{target}",
                    "to_node_id": target,
                    "to_port": "semantic_artifact",
                    "record_ids": ["non-batch-plan"],
                },
            )
            for target in ("non-batch-verifier", "planner-1")
        ],
    ]
    events.extend(
        event(kind, payload, position=position + offset)
        for offset, (kind, payload) in enumerate(payloads, 1)
    )
    assert accepted_declared_batch_ids(build_projection(events)) == {"batch-1", "batch-2"}
    final_node = {
        "node_id": "later-bound-final-check",
        "kind": "check",
        "role": "acceptance_gate",
        "semantic_stage": "final_acceptance",
        "state": "planned",
        "command_definition": {"argv": ["true"]},
        "inputs": [
            {
                "port": "verification_evidence",
                "direction": "input",
                "schema": "VerificationReport",
                "required": True,
            }
        ],
    }
    if case == "ordered":
        final_node["declared_batch_ids"] = ["batch-1", "batch-2"]
    create = _submit(
        events,
        [
            {
                "op": "create_node",
                "node": final_node,
            }
        ],
    )
    assert any(item.event_type == "graph_patch_accepted" for item in create), [
        item.payload.get("reason") for item in create
    ]
    position = max(item.position for item in events)
    events.extend(
        item.model_copy(update={"position": position + offset})
        for offset, item in enumerate(create, 1)
    )
    edge = {
        "op": "create_edge",
        "edge_id": "later-bind-evidence",
        "from_node_id": "verifier-batch-1",
        "from_port": "verification_report",
        "to_node_id": "later-bound-final-check",
        "to_port": "verification_evidence",
        "required": case != "optional",
        "accepted_record_selector": {
            "record_type": "verification_report",
            "schema": "VerificationReport",
            "outcome": "passed",
        },
    }
    if case == "unrelated-verifier":
        edge["from_node_id"] = "non-batch-verifier"
    elif case == "wildcard":
        edge.update(from_node_id="*", from_node_kind="verifier", from_node_role="verifier")
    if case == "unrelated-node":
        operations = [
            {
                "op": "create_node",
                "node": {
                    "node_id": "unrelated-check",
                    "kind": "check",
                    "role": "batch_check",
                    "command_definition": {"argv": ["true"]},
                },
            }
        ]
    else:
        operations = [edge]
    connect = _submit(events, operations)
    expected = (
        "graph_patch_accepted"
        if case in {"ordered", "unrelated-verifier", "unrelated-node"}
        else "graph_patch_rejected"
    )
    assert any(item.event_type == expected for item in connect), [item.payload for item in connect]
