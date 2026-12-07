"""Final-horizon patches must preserve their selected plan's batch order."""

import copy
from typing import Any

import pytest

from orchestrator.graph import (
    DECISION_PLAN_SCHEMA_ID,
    FakeClock,
    EventEnvelope,
    PatchCommandContext,
    PatchEnvelope,
    PatchOp,
    PatchValidationResult,
    SequentialIdGenerator,
    accepted_declared_batch_ids,
    apply_command,
    build_projection,
    decision_plan_declaration,
    validate_patch,
)
from tests.unit.graph_test_utils import event
from tests.unit.test_graph_decisions import _valid_plan
from tests.unit.test_reliable_plan_region_constructor import (
    _base_events,
    _expand,
    _plan_record,
    _plan_verification_record,
    _sealed_assignment_carrier,
    _semantic_args,
)


def _final_horizon_fixture() -> tuple[list[EventEnvelope], list[dict[str, Any]]]:
    base_events = _base_events(successor=True, remaining=1)
    base_events[0] = event(
        "node_created",
        {
            **base_events[0].payload,
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
            "reliable_plan_assignment_carrier": _sealed_assignment_carrier(),
            "reliable_plan_selected_runner_type": "codex_server",
        },
        position=0,
    )
    events = [
        *base_events,
        event(
            "node_created",
            {
                "node_id": "worker-discovery",
                "kind": "worker",
                "role": "discovery",
                "state": "completed",
            },
            position=4,
        ),
        event(
            "node_created",
            {
                "node_id": "verifier-plan",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "semantic_stage": "plan_verification",
            },
            position=5,
        ),
        event("output_record_accepted", _plan_record(), position=6),
        event("output_record_accepted", _plan_verification_record(), position=7),
        event(
            "node_created",
            {
                "node_id": "verifier-batch-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
                "task_region_id": "batch-1-region",
            },
            position=8,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "dynamic-graph-feature",
                    "name": "Dynamic graph feature",
                    "content_hash": "hash",
                    "step_count": 1,
                    "task_count": 1,
                    "dynamic_feature": {
                        "hidden_oracle_command": "true",
                        "acceptance_command": "true",
                    },
                },
            },
            position=9,
        ),
        event(
            "node_created",
            {
                "node_id": "worker-batch-1",
                "kind": "worker",
                "role": "implementer",
                "state": "completed",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
                "task_region_id": "batch-1-region",
            },
            position=10,
        ),
        event(
            "node_created",
            {
                "node_id": "check-batch-1",
                "kind": "check",
                "role": "batch_check",
                "state": "completed",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
                "task_region_id": "batch-1-region",
            },
            position=11,
        ),
        event(
            "edge_created",
            {
                "edge_id": "edge-worker-batch-1-verifier",
                "from_node_id": "worker-batch-1",
                "from_port": "candidate",
                "to_node_id": "verifier-batch-1",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            },
            position=12,
        ),
        event(
            "edge_created",
            {
                "edge_id": "edge-check-batch-1-verifier",
                "from_node_id": "check-batch-1",
                "from_port": "check_result",
                "to_node_id": "verifier-batch-1",
                "to_port": "check_result_1",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "any_of",
                    "selectors": [
                        {
                            "record_type": "check_result",
                            "schema": "CheckResult",
                            "status": "passed",
                        },
                        {
                            "record_type": "check_result",
                            "schema": "CheckResult",
                            "status": "failed",
                        },
                    ],
                },
            },
            position=13,
        ),
        event(
            "input_bound",
            {
                "to_node_id": "planner-1",
                "to_port": "verification_report",
                "record_ids": ["plan-verification-passed"],
            },
            position=14,
        ),
        event(
            "edge_created",
            {
                "edge_id": "plan-to-verifier",
                "from_node_id": "worker-discovery",
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-plan",
                "to_port": "semantic_artifact",
                "required": True,
            },
            position=15,
        ),
        event(
            "input_bound",
            {
                "edge_id": "plan-to-verifier",
                "to_node_id": "verifier-plan",
                "to_port": "semantic_artifact",
                "record_ids": ["accepted-plan"],
            },
            position=16,
        ),
    ]
    projection = build_projection(events)
    operations = _expand(projection, _semantic_args(scope="batch-2", dependencies=["batch-1"]))
    return events, operations


def _without_reliable_plan_skeleton(events: list[EventEnvelope]) -> list[EventEnvelope]:
    parent = {
        key: value
        for key, value in events[0].payload.items()
        if key
        not in {
            "reliable_plan_skeleton_id",
            "reliable_plan_assignment_carrier",
            "reliable_plan_selected_runner_type",
            "reliable_plan_one_horizon_authorized",
            "reliable_plan_remaining_horizons",
        }
    }
    return [event("node_created", parent, position=0), *events[1:]]


def _submit(events: list[EventEnvelope], operations: list[dict[str, Any]]) -> list[EventEnvelope]:
    position = max(item.position for item in events)
    return apply_command(
        build_projection(events),
        events,
        "submit_patch",
        {"patch_id": "patch-stable", "base_graph_position": position, "ops": operations},
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=position,
            proposed_by_node_id="planner-1",
            actor_role="planner",
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("sealed", [True, False], ids=["sealed-plan", "generic-planner"])
@pytest.mark.parametrize("stage", ["final_acceptance", "final_audit", "final_gate"])
def test_final_horizon_rejects_reversed_accepted_plan_batch_order(stage: str, sealed: bool) -> None:
    events, operations = _final_horizon_fixture()
    if not sealed:
        events = _without_reliable_plan_skeleton(events)
    projection = build_projection(events)
    position = max(item.position for item in events)

    def validate(ops: list[dict[str, Any]]) -> PatchValidationResult:
        return validate_patch(
            PatchEnvelope(
                patch_id="patch-stable",
                proposed_by_node_id="planner-1",
                base_graph_position=position,
                ops=[PatchOp(**op) for op in ops],
            ),
            current_position=position,
            events_since_base=[],
            projection=projection,
            actor_role="planner",
        )

    baseline = validate(operations)
    assert baseline.accepted is True, baseline.rejection_reason
    baseline_events = _submit(events, operations)
    assert any(event.event_type == "graph_patch_accepted" for event in baseline_events), [
        event.payload.get("reason") for event in baseline_events
    ]
    altered = copy.deepcopy(operations)
    node = next(
        op["node"]
        for op in altered
        if op.get("node", {}).get("semantic_stage") == stage
        or (stage == "final_gate" and op.get("node", {}).get("kind") == "final_gate")
    )
    assert node["declared_batch_ids"] == ["batch-1", "batch-2"]
    node["declared_batch_ids"] = ["batch-2", "batch-1"]
    altered_events = _submit(events, altered)
    assert any(event.event_type == "graph_patch_rejected" for event in altered_events), [
        event.event_type for event in altered_events
    ]
    rejected = validate(altered)
    assert rejected.accepted is False
    assert rejected.rejection_reason is not None
    assert "order" in rejected.rejection_reason


@pytest.mark.graph_qualification
def test_generic_final_obligation_without_a_plan_remains_admissible() -> None:
    events = [
        event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "leased"},
            position=0,
        )
    ]
    operations = [
        {
            "op": "create_node",
            "node": {
                "node_id": "final-check",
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
        item.payload for item in emitted
    ]


@pytest.mark.graph_qualification
def test_generic_final_obligation_rejects_bound_unselected_plan_without_other_authority() -> None:
    events, _operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    events = [
        item
        for item in events
        if not (
            (
                item.event_type == "output_record_accepted"
                and item.payload.get("record_id") == "plan-verification-passed"
            )
            or (
                item.event_type == "input_bound"
                and item.payload.get("to_node_id") in {"planner-1", "verifier-plan"}
            )
        )
    ]
    position = max(item.position for item in events)
    events.extend(
        [
            event(
                "edge_created",
                {
                    "edge_id": "unselected-plan-to-planner",
                    "from_node_id": "worker-discovery",
                    "from_port": "semantic_artifact",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "required": True,
                },
                position=position + 1,
            ),
            event(
                "input_bound",
                {
                    "edge_id": "unselected-plan-to-planner",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "record_ids": ["accepted-plan"],
                },
                position=position + 2,
            ),
        ]
    )
    assert accepted_declared_batch_ids(build_projection(events)) == set()
    operations = [
        {
            "op": "create_node",
            "node": {
                "node_id": "final-check",
                "kind": "check",
                "role": "acceptance_gate",
                "semantic_stage": "final_acceptance",
                "command_definition": {"argv": ["true"]},
            },
        }
    ]
    emitted = _submit(events, operations)
    rejected = next((item for item in emitted if item.event_type == "graph_patch_rejected"), None)
    assert rejected is not None, [item.event_type for item in emitted]
    assert "one exact bound accepted implementation plan" in str(rejected.payload.get("reason"))


@pytest.mark.graph_qualification
def test_generic_final_obligation_rejects_bound_plan_with_malformed_batch_order() -> None:
    events, _operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    for index, item in enumerate(events):
        if item.event_type != "output_record_accepted":
            continue
        payload = copy.deepcopy(item.payload)
        if payload.get("record_id") == "schema-plan-v1":
            payload["value"]["json_schema"] = {"type": "object"}
        elif payload.get("record_id") == "accepted-plan":
            payload["value"]["content"] = {"batches": "not-an-ordered-batch-list"}
        else:
            continue
        events[index] = item.model_copy(update={"payload": payload})
    position = max(item.position for item in events)
    events.extend(
        [
            event(
                "edge_created",
                {
                    "edge_id": "malformed-plan-to-planner",
                    "from_node_id": "worker-discovery",
                    "from_port": "semantic_artifact",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "required": True,
                },
                position=position + 1,
            ),
            event(
                "input_bound",
                {
                    "edge_id": "malformed-plan-to-planner",
                    "to_node_id": "planner-1",
                    "to_port": "semantic_artifact",
                    "record_ids": ["accepted-plan"],
                },
                position=position + 2,
            ),
        ]
    )
    assert accepted_declared_batch_ids(build_projection(events)) == set()
    operations = [
        {
            "op": "create_node",
            "node": {
                "node_id": "final-check",
                "kind": "check",
                "role": "acceptance_gate",
                "semantic_stage": "final_acceptance",
                "command_definition": {"argv": ["true"]},
            },
        }
    ]
    emitted = _submit(events, operations)
    rejected = next((item for item in emitted if item.event_type == "graph_patch_rejected"), None)
    assert rejected is not None, [item.event_type for item in emitted]
    assert "requires an accepted plan with ordered batches" in str(rejected.payload.get("reason"))


@pytest.mark.graph_qualification
@pytest.mark.parametrize("case", ["unrelated", "reversed", "missing-declaration"])
def test_selected_non_batch_plan_does_not_override_independent_batch_obligations(case: str) -> None:
    events, operations = _final_horizon_fixture()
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
        (
            "edge_created",
            {
                "edge_id": "non-batch-to-verifier",
                "from_node_id": "non-batch-worker",
                "from_port": "semantic_artifact",
                "to_node_id": "non-batch-verifier",
                "to_port": "semantic_artifact",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "non-batch-to-verifier",
                "to_node_id": "non-batch-verifier",
                "to_port": "semantic_artifact",
                "record_ids": ["non-batch-plan"],
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "non-batch-to-planner",
                "from_node_id": "non-batch-worker",
                "from_port": "semantic_artifact",
                "to_node_id": "planner-1",
                "to_port": "semantic_artifact",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "non-batch-to-planner",
                "to_node_id": "planner-1",
                "to_port": "semantic_artifact",
                "record_ids": ["non-batch-plan"],
            },
        ),
    ]
    events.extend(
        event(kind, payload, position=position + offset)
        for offset, (kind, payload) in enumerate(payloads, 1)
    )
    assert accepted_declared_batch_ids(build_projection(events)) == {"batch-1", "batch-2"}
    if case == "unrelated":
        operations = [
            {
                "op": "create_node",
                "node": {
                    "node_id": "independent-final-check",
                    "kind": "check",
                    "role": "acceptance_gate",
                    "semantic_stage": "final_acceptance",
                    "command_definition": {"argv": ["true"]},
                },
            }
        ]
    else:
        final_acceptance = next(
            op["node"]
            for op in operations
            if op.get("node", {}).get("semantic_stage") == "final_acceptance"
        )
        if case == "reversed":
            final_acceptance["declared_batch_ids"] = ["batch-2", "batch-1"]
        else:
            final_acceptance.pop("declared_batch_ids")
    emitted = _submit(events, operations)
    expected = "graph_patch_accepted" if case == "unrelated" else "graph_patch_rejected"
    assert any(item.event_type == expected for item in emitted), [item.payload for item in emitted]


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    "selected_plan",
    ["none", "accepted-plan", "accepted-plan-reversed", "unselected-plan", "research-brief"],
)
def test_generic_final_horizon_requires_unambiguous_plan_order(selected_plan: str) -> None:
    events, operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)
    second_plan = copy.deepcopy(_plan_record())
    second_plan["record_id"] = "accepted-plan-reversed"
    second_plan["producer_node_id"] = "worker-discovery-reversed"
    second_plan["value"]["content"]["batches"] = [
        {"batch_id": "batch-2"},
        {"batch_id": "batch-1"},
    ]
    second_report = copy.deepcopy(_plan_verification_record())
    second_report.update(
        record_id="plan-verification-reversed",
        producer_node_id="verifier-plan-reversed",
        candidate_id="accepted-plan-reversed",
        candidate_record_id="accepted-plan-reversed",
        candidate_record_ids=["accepted-plan-reversed"],
        evaluated_record_ids=["accepted-plan-reversed", "requirement-record-1"],
    )
    position = max(item.position for item in events)
    events.extend(
        [
            event(
                "node_created",
                {
                    "node_id": "worker-discovery-reversed",
                    "kind": "worker",
                    "role": "discovery",
                    "state": "completed",
                },
                position=position + 1,
            ),
            event(
                "node_created",
                {
                    "node_id": "verifier-plan-reversed",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "completed",
                    "semantic_stage": "plan_verification",
                },
                position=position + 2,
            ),
            event("output_record_accepted", second_plan, position=position + 3),
            event(
                "edge_created",
                {
                    "edge_id": "reversed-plan-to-verifier",
                    "from_node_id": "worker-discovery-reversed",
                    "from_port": "semantic_artifact",
                    "to_node_id": "verifier-plan-reversed",
                    "to_port": "semantic_artifact",
                    "required": True,
                },
                position=position + 4,
            ),
            event(
                "input_bound",
                {
                    "edge_id": "reversed-plan-to-verifier",
                    "to_node_id": "verifier-plan-reversed",
                    "to_port": "semantic_artifact",
                    "record_ids": ["accepted-plan-reversed"],
                },
                position=position + 5,
            ),
            event("output_record_accepted", second_report, position=position + 6),
        ]
    )
    if selected_plan in {"unselected-plan", "research-brief"}:
        position = max(item.position for item in events)
        unselected = copy.deepcopy(_plan_record())
        unselected["record_id"] = selected_plan
        unselected["producer_node_id"] = "worker-discovery-unselected"
        if selected_plan == "research-brief":
            unselected["value"]["semantic_role"] = "research_brief"
        events.extend(
            [
                event(
                    "node_created",
                    {
                        "node_id": "worker-discovery-unselected",
                        "kind": "worker",
                        "role": "discovery",
                        "state": "completed",
                    },
                    position=position + 1,
                ),
                event("output_record_accepted", unselected, position=position + 2),
            ]
        )
    if selected_plan != "none":
        position = max(item.position for item in events)
        plan_source = {
            "accepted-plan": "worker-discovery",
            "accepted-plan-reversed": "worker-discovery-reversed",
            "unselected-plan": "worker-discovery-unselected",
            "research-brief": "worker-discovery-unselected",
        }[selected_plan]
        events.extend(
            [
                event(
                    "edge_created",
                    {
                        "edge_id": "selected-plan-to-planner",
                        "from_node_id": plan_source,
                        "from_port": "semantic_artifact",
                        "to_node_id": "planner-1",
                        "to_port": "semantic_artifact",
                        "required": True,
                    },
                    position=position + 1,
                ),
                event(
                    "input_bound",
                    {
                        "edge_id": "selected-plan-to-planner",
                        "to_node_id": "planner-1",
                        "to_port": "semantic_artifact",
                        "record_ids": [selected_plan],
                    },
                    position=position + 2,
                ),
            ]
        )
    emitted = _submit(events, operations)
    expected = (
        "graph_patch_accepted" if selected_plan == "accepted-plan" else "graph_patch_rejected"
    )
    assert any(item.event_type == expected for item in emitted), [item.payload for item in emitted]
    if selected_plan != "accepted-plan":
        rejection = next(item for item in emitted if item.event_type == "graph_patch_rejected")
        expected_reason = {
            "none": "unambiguous accepted plan batch order",
            "accepted-plan-reversed": "order must match the accepted plan",
            "unselected-plan": "one exact bound accepted implementation plan",
            "research-brief": "unambiguous accepted plan batch order",
        }[selected_plan]
        assert expected_reason in str(rejection.payload.get("reason"))


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    ("original_passed", "bound_original", "accepted"),
    [
        (False, False, True),
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ],
    ids=["superseded", "bind-superseded", "verified-ambiguous", "bind-verified"],
)
def test_generic_final_order_uses_effective_decision_plan_authority(
    original_passed: bool, bound_original: bool, accepted: bool
) -> None:
    events, _operations = _final_horizon_fixture()
    events = _without_reliable_plan_skeleton(events)

    def plan_content(first: str, second: str) -> dict[str, Any]:
        content = _valid_plan()
        content["batches"][0]["key"] = first
        content["batches"][1]["key"] = second
        content["batches"][1]["depends_on"] = [first]
        return content

    for index, item in enumerate(events):
        if item.event_type != "output_record_accepted":
            continue
        payload = copy.deepcopy(item.payload)
        if payload.get("record_id") == "schema-plan-v1":
            payload["value"]["schema_id"] = DECISION_PLAN_SCHEMA_ID
            payload["value"]["json_schema"] = decision_plan_declaration().json_schema
        elif payload.get("record_id") == "accepted-plan":
            payload["value"]["schema_id"] = DECISION_PLAN_SCHEMA_ID
            payload["value"]["content"] = plan_content("old-a", "old-b")
        elif payload.get("record_id") == "plan-verification-passed" and not original_passed:
            payload["outcome"] = "failed"
            payload["value"]["outcome"] = "failed"
        else:
            continue
        events[index] = item.model_copy(update={"payload": payload})

    amended = copy.deepcopy(_plan_record())
    amended["record_id"] = "amended-plan"
    amended["producer_node_id"] = "amendment-worker"
    amended["value"].update(
        schema_id=DECISION_PLAN_SCHEMA_ID,
        content=plan_content("new-a", "new-b"),
        supersedes_record_id="accepted-plan",
        source_record_ids=["requirement-record-1", "accepted-plan"],
    )
    position = max(item.position for item in events)
    events.extend(
        [
            event(
                "node_created",
                {"node_id": "amendment-worker", "kind": "worker", "state": "completed"},
                position=position + 1,
            ),
            event(
                "node_created",
                {
                    "node_id": "amendment-verifier",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "completed",
                    "semantic_stage": "plan_verification",
                },
                position=position + 2,
            ),
            event("output_record_accepted", amended, position=position + 3),
            event(
                "edge_created",
                {
                    "edge_id": "amendment-to-verifier",
                    "from_node_id": "amendment-worker",
                    "from_port": "semantic_artifact",
                    "to_node_id": "amendment-verifier",
                    "to_port": "semantic_artifact",
                    "required": True,
                },
                position=position + 4,
            ),
            event(
                "input_bound",
                {
                    "edge_id": "amendment-to-verifier",
                    "to_node_id": "amendment-verifier",
                    "to_port": "semantic_artifact",
                    "record_ids": ["amended-plan"],
                },
                position=position + 5,
            ),
        ]
    )
    if bound_original:
        position = max(item.position for item in events)
        events.extend(
            [
                event(
                    "edge_created",
                    {
                        "edge_id": "original-to-planner",
                        "from_node_id": "worker-discovery",
                        "from_port": "semantic_artifact",
                        "to_node_id": "planner-1",
                        "to_port": "semantic_artifact",
                        "required": True,
                    },
                    position=position + 1,
                ),
                event(
                    "input_bound",
                    {
                        "edge_id": "original-to-planner",
                        "to_node_id": "planner-1",
                        "to_port": "semantic_artifact",
                        "record_ids": ["accepted-plan"],
                    },
                    position=position + 2,
                ),
            ]
        )
    expected_batches = {"new-a", "new-b"}
    if original_passed:
        expected_batches |= {"old-a", "old-b"}
    assert accepted_declared_batch_ids(build_projection(events)) == expected_batches
    operations = [
        {
            "op": "create_node",
            "node": {
                "node_id": "final-check",
                "kind": "check",
                "role": "acceptance_gate",
                "semantic_stage": "final_acceptance",
                "declared_batch_ids": ["old-a", "old-b"] if bound_original else ["new-a", "new-b"],
                "command_definition": {"argv": ["true"]},
            },
        }
    ]
    emitted = _submit(events, operations)
    expected = "graph_patch_accepted" if accepted else "graph_patch_rejected"
    assert any(item.event_type == expected for item in emitted), [item.payload for item in emitted]
