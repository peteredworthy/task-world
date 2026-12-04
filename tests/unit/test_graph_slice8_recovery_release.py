"""Unit closure gates do not block unrelated exact evidence or non-unit recovery."""

import pytest

from orchestrator.graph import build_projection, input_bindings_for_node_view, node_states_view
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    _check_record,
    unit_routine,
)
from tests.unit.test_graph_planner_task_units import _accepted

pytestmark = pytest.mark.graph_qualification


def _close_first_unit(run: UnitRun) -> None:
    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")


def test_exact_wildcard_record_does_not_wait_for_an_unrelated_unit() -> None:
    run = UnitRun(unit_routine(steps=2)).start()
    report_id = "verification-verifier-s-01-t-01-candidate-s-01-t-01-1"
    ops = [
        {
            "op": "create_node",
            "node": {
                "node_id": "successor-test",
                "kind": "planner",
                "role": "planner",
                "state": "planned",
                "base_snapshot_selection": "latest_accepted",
                "inputs": [
                    {
                        "port": "verification_report",
                        "direction": "input",
                        "schema": "VerificationReport",
                        "required": True,
                    }
                ],
            },
        },
        {
            "op": "create_edge",
            "edge_id": "verifiers-successor",
            "from_node_id": "*",
            "from_node_kind": "verifier",
            "from_port": "verification_report",
            "to_node_id": "successor-test",
            "to_port": "verification_report",
            "required": True,
            "accepted_record_selector": {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
                "record_id": report_id,
            },
        },
    ]
    _, run.events, run.projection = _accepted(run, ops)
    _close_first_unit(run)
    assert input_bindings_for_node_view(run.projection, "successor-test")[
        "verification_report"
    ].record_ids == [report_id]
    result = run.command(
        "schedule_tick",
        {"max_grants": 10, "lease_seconds": 600, "priorities": {"successor-test": 100}},
    )
    grants = [
        event.payload.get("node_id")
        for event in result.events
        if event.event_type == "lease_granted"
    ]
    assert "successor-test" in grants
    assert node_states_view(build_projection(run.events))["successor-test"] == "leased"


@pytest.mark.parametrize(
    "kind,role", [("planner", "gap_planner"), ("gap_planner", None)], ids=["role", "legacy-kind"]
)
@pytest.mark.parametrize("selector_shape", ["leaf", "any-of", "mixed-type", "mixed-same-port"])
def test_nonunit_check_failure_reaches_recovery_while_other_unit_is_open(
    kind: str,
    role: str | None,
    selector_shape: str,
) -> None:
    run = UnitRun(unit_routine(steps=2)).start()
    failed_selector = {"record_type": "check_result", "schema": "CheckResult", "status": "failed"}
    options = [failed_selector]
    if selector_shape == "mixed-type":
        options.append(
            {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
            }
        )
    if selector_shape == "mixed-same-port":
        options.append(
            {
                "record_type": "check_result",
                "schema": "CheckResult",
                "status": "passed",
                "record_id": "check-result-check-s-02-t-02-auto_verify-lint-candidate-s-02-t-02-1",
            }
        )
    selector = (
        failed_selector
        if selector_shape == "leaf"
        else {"record_type": "any_of", "selectors": options}
    )
    ops = [
        {
            "op": "create_node",
            "node": {
                "node_id": "check-nonunit",
                "kind": "check",
                "role": "batch_check",
                "state": "planned",
                "command_definition": {"argv": ["true"]},
                "base_snapshot_selection": "latest_accepted",
            },
        },
        {
            "op": "create_node",
            "node": {
                "node_id": "gap-nonunit",
                "kind": kind,
                "role": role,
                "state": "planned",
                "base_snapshot_selection": "latest_accepted",
            },
        },
        {
            "op": "create_edge",
            "edge_id": "all-checks-to-gap",
            "from_node_id": "*",
            "from_node_kind": "check",
            "from_port": "check_result",
            "to_node_id": "gap-nonunit",
            "to_port": "verification_evidence",
            "required": True,
            "accepted_record_selector": selector,
        },
    ]
    _, run.events, run.projection = _accepted(run, ops)
    _close_first_unit(run)
    first = next(
        facts for facts in run.units().values() if facts.unit.worker_node_id == "worker-s-01-t-01"
    )
    assert first.unit.status == "closed"
    assert "check-nonunit" in run.tick()
    lease = run.leases.pop("check-nonunit")
    record = _check_record(
        "check-nonunit",
        first.unit_id,
        first.unit.current_candidate_id,
        first.unit.revision,
        lease,
        "fail",
    )
    result = run.command(
        "submit_callback", _callback_payload("check-nonunit", lease, len(run.events) - 1, [record])
    )
    assert any(event.event_type == "callback_accepted" for event in result.events)
    assert input_bindings_for_node_view(run.projection, "gap-nonunit")[
        "verification_evidence"
    ].record_ids == [record["record_id"]]
    assert "gap-nonunit" in run.tick()
    assert node_states_view(build_projection(run.events))["gap-nonunit"] == "running"
