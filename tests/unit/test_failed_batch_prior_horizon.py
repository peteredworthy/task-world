"""Failed current work never substitutes for the exact passed predecessor."""

from __future__ import annotations

from typing import Any

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command,
    compile_batch_decision,
    compile_correction_decision,
    reduce_event,
    resolve_correction_decision_context,
    input_bindings_view,
    output_record_payloads_view,
)
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.test_successor_amendment_decision import (
    _two_batch_events,
    _projection_with_bound_next_successor,
)


pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize("break_predecessor", [False, True])
def test_failed_second_batch_amendment_retains_exact_previous_passing_horizon(
    break_predecessor: bool,
) -> None:
    projection, planner_id = _projection_with_bound_next_successor(_two_batch_events(horizon=1))
    events: list[Any] = []
    position = 999
    compiled = compile_batch_decision(
        projection,
        node_id=planner_id,
        decision_request_id="materialize-second-batch",
        base_graph_position=position,
        answer={
            "disposition": "proceed",
            "implementation_notes": "Implement only the second batch.",
        },
    )
    patch = apply_command(
        projection,
        events,
        "submit_patch",
        {"patch_id": compiled.patch_id, "base_graph_position": position, "ops": list(compiled.ops)},
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=position,
            proposed_by_node_id=planner_id,
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert patch[0].event_type == "graph_patch_accepted", patch
    for item in patch:
        position += 1
        payload = dict(item.payload)
        if item.event_type == "input_bound":
            payload["bound_at_position"] = position
            payload["record_bound_positions"] = dict.fromkeys(payload["record_ids"], position)
        projection = reduce_event(
            projection,
            item.model_copy(update={"position": position, "payload": payload}),
            enforce_relationships=True,
        )

    def append(kind: str, payload: dict[str, Any]) -> None:
        nonlocal projection, position
        position += 1
        if kind == "output_record_accepted":
            payload = {**payload, "graph_position": position}
        projection = reduce_event(
            projection, graph_event(kind, payload, position=position), enforce_relationships=True
        )

    append(
        "output_record_accepted",
        {**compiled.decision_record.model_dump(mode="json"), "graph_position": position + 1},
    )
    nodes = [op["node"] for op in compiled.ops if op.get("op") == "create_node"]
    worker = next(node for node in nodes if node.get("kind") == "worker")
    verifier = next(
        node
        for node in nodes
        if node.get("kind") == "verifier" and node.get("semantic_stage") == "effectful_batch"
    )
    check = next(
        node
        for node in nodes
        if node.get("kind") == "check" and node.get("semantic_stage") == "effectful_batch"
    )
    gap = next(
        node for node in nodes if str(node.get("node_id", "")).startswith("planner-gap-batch-")
    )
    append(
        "output_record_accepted",
        {
            "record_id": "candidate-api-failed",
            "record_type": "candidate",
            "record_kind": "output",
            "producer_node_id": worker["node_id"],
            "port": "candidate",
            "schema": "ImplementationCandidate",
            "candidate_id": "candidate-api-failed",
            "task_region_id": worker["task_region_id"],
            "attempt_number": 1,
            "value": {"summary": "Second batch failed substantive verification."},
        },
    )
    append(
        "output_record_accepted",
        {
            "record_id": "check-api-passed",
            "record_type": "check_result",
            "record_kind": "output",
            "producer_node_id": check["node_id"],
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": "candidate-api-failed",
            "task_region_id": worker["task_region_id"],
            "attempt_number": 1,
            "value": {
                "status": "passed",
                "classification": "passed",
                "command_id": "unit",
                "command_text": "pytest",
                "command": {"argv": ["pytest"]},
                "worktree_path": "/tmp/prototype",
                "base_snapshot_id": "api-snapshot",
                "execution_id": "api-check",
                "exit_code": 0,
                "duration_ms": 1,
                "stdout_tail": "passed",
                "stderr_tail": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
                "timeout_seconds": 10.0,
                "environment_policy": {},
            },
        },
    )
    append(
        "output_record_accepted",
        {
            "record_id": "verification-api-failed",
            "record_type": "verification_report",
            "record_kind": "verification",
            "producer_node_id": verifier["node_id"],
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": "candidate-api-failed",
            "candidate_record_id": "candidate-api-failed",
            "candidate_record_ids": ["candidate-api-failed"],
            "task_region_id": worker["task_region_id"],
            "outcome": "failed",
            "value": {"outcome": "failed", "grades": []},
            "evaluated_record_ids": ["candidate-api-failed", "check-api-passed"],
        },
    )
    for edge in (
        op
        for op in compiled.ops
        if op.get("op") == "create_edge" and op.get("to_node_id") == gap["node_id"]
    ):
        record_id = (
            "routine-snapshot-record"
            if edge["to_port"] == "routine_snapshot"
            else "verification-api-failed"
        )
        authority = (
            input_bindings_view(projection).get(planner_id, {}).get("routine_snapshot")
            if edge["to_port"] == "routine_snapshot"
            else None
        )
        append(
            "input_bound",
            {
                "edge_id": edge["edge_id"],
                "to_node_id": gap["node_id"],
                "to_port": edge["to_port"],
                "record_ids": [record_id],
                "bound_at_position": authority.bound_at_position
                if authority is not None
                else position + 1,
                "record_bound_positions": dict(authority.record_bound_positions)
                if authority is not None and authority.record_bound_positions is not None
                else {record_id: position + 1},
            },
        )
    if break_predecessor:
        # Replay a conflicting prior-report binding instead of modifying the
        # projection's internal topology. Both reports exist, but this one is
        # the plan-verification report, not the exact passing batch horizon.
        wrong_report = output_record_payloads_view(projection)["plan-passed"]
        append(
            "edge_created",
            {
                "edge_id": "wrong-prior-report",
                "from_node_id": wrong_report.producer_node_id,
                "from_port": wrong_report.port,
                "to_node_id": planner_id,
                "to_port": "verification_report",
                "required": True,
                "binding_policy": "bind_latest",
            },
        )
        append(
            "input_bound",
            {
                "edge_id": "wrong-prior-report",
                "to_node_id": planner_id,
                "to_port": "verification_report",
                "record_ids": ["plan-passed"],
                "bound_at_position": position + 1,
                "record_bound_positions": {"plan-passed": position + 1},
            },
        )
        assert input_bindings_view(projection)[planner_id]["verification_report"].record_ids == [
            "plan-passed"
        ]
        with pytest.raises(ValueError, match="previous passing horizon"):
            resolve_correction_decision_context(projection, gap["node_id"])
    else:
        resolved = resolve_correction_decision_context(projection, gap["node_id"])
        assert resolved.horizon_verification_record_id == "batch-core-passed"
        amendment = compile_correction_decision(
            projection,
            node_id=gap["node_id"],
            decision_request_id="refine-failed-second",
            base_graph_position=position,
            answer={
                "disposition": "plan_revision",
                "reason": "Strengthen the failed second batch.",
                "amendment": {
                    "refinements": [
                        {
                            "batch": "api",
                            "review_points": ["Directly inspect the repaired candidate."],
                        }
                    ]
                },
            },
        )
        successor = next(
            op["node"]
            for op in amendment.ops
            if op.get("op") == "create_node"
            and op["node"].get("semantic_stage") == "successor_planning"
        )
        horizon_edge = next(
            op
            for op in amendment.ops
            if op.get("op") == "create_edge"
            and op.get("to_node_id") == successor["node_id"]
            and op.get("to_port") == "verification_report"
        )
        assert (
            horizon_edge["from_node_id"]
            == output_record_payloads_view(projection)["batch-core-passed"].producer_node_id
        )
        assert "batch-core-passed" in amendment.read_set
        assert "batch-core-passed" in amendment.semantic_records[0].value.source_record_ids
