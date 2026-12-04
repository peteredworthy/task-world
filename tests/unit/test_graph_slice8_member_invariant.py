"""Run-wide final gating does not prevent a unit's candidate-bound check."""

import pytest

from orchestrator.graph import task_units_view
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    _verification_record,
    unit_routine,
)
from tests.unit.test_graph_planner_task_units import _accepted, _horizon_ops

pytestmark = pytest.mark.graph_qualification


def test_candidate_bound_invariant_check_runs_with_its_open_unit() -> None:
    run = UnitRun(unit_routine(steps=1)).start()
    ops = _horizon_ops()
    for op in ops:
        if op.get("op") != "create_node":
            continue
        node = op["node"]
        if node.get("node_id") == "check-region-new":
            node["role"] = "invariant_gate"
        if node.get("kind") in {"check", "verifier"}:
            node["base_snapshot_selection"] = "candidate_under_test"
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "snapshot-new-worker",
            "from_node_id": "routine-snapshot",
            "from_port": "snapshot",
            "to_node_id": "worker-implementation-region-new",
            "to_port": "routine_snapshot",
            "required": True,
        }
    )
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "verifier-to-unit-invariant",
            "from_node_id": "verifier-validation-region-new",
            "from_port": "verification_report",
            "to_node_id": "check-region-new",
            "to_port": "verification_evidence",
            "required": True,
            "accepted_record_selector": {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
            },
        }
    )
    _, run.events, run.projection = _accepted(run, ops)
    assert "check-region-new" in task_units_view(run.projection)["region-new"].unit.member_node_ids
    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")
    assert "worker-implementation-region-new" in run.tick()
    run.deliver("worker-implementation-region-new")
    assert "verifier-validation-region-new" in run.tick()
    lease = run.leases.pop("verifier-validation-region-new")
    unit = task_units_view(run.projection)["region-new"].unit
    record = _verification_record(
        "verifier-validation-region-new", "region-new", unit.current_candidate_id, "REQ-1", "pass"
    )
    result = run.command(
        "submit_callback",
        _callback_payload("verifier-validation-region-new", lease, len(run.events) - 1, [record]),
    )
    assert any(event.event_type == "callback_accepted" for event in result.events)
    assert "check-region-new" in run.tick()
