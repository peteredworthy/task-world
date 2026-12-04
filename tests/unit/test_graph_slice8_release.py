"""An unfinished unit cannot release stale evaluator evidence to a successor."""

from copy import deepcopy

import pytest

from orchestrator.graph import (
    build_projection,
    input_bindings_for_node_view,
    file_state_records_view,
    node_payload_view,
    output_record_payloads_view,
    task_units_view,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    _check_record,
    unit_routine,
)
from tests.unit.test_graph_planner_task_units import _accepted

pytestmark = pytest.mark.graph_qualification


def test_successor_waits_for_accepted_revision_and_replay_preserves_evidence() -> None:
    run = UnitRun(unit_routine(steps=2)).start()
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
            "edge_id": "verifier-successor",
            "from_node_id": "verifier-s-01-t-01",
            "from_port": "verification_report",
            "to_node_id": "successor-test",
            "to_port": "verification_report",
            "required": True,
            "accepted_record_selector": {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
            },
        },
    ]
    _, run.events, run.projection = _accepted(run, ops)

    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    assert not input_bindings_for_node_view(run.projection, "successor-test")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="fail")
    assert next(iter(task_units_view(run.projection).values())).unit.revision == 2
    assert not input_bindings_for_node_view(run.projection, "successor-test")
    assert "successor-test" not in run.tick()

    revision_ops = deepcopy(ops)
    revision_ops[0]["node"]["node_id"] = "successor-during-revision"
    revision_ops[1]["edge_id"] = "verifier-successor-during-revision"
    revision_ops[1]["to_node_id"] = "successor-during-revision"
    final = instantiate_horizon_template("final_invariant_region", region_id="world-final")
    final["ops"][0]["node"]["command_definition"] = {"argv": ["true"]}
    final["ops"][0]["node"]["base_snapshot_selection"] = "latest_accepted"
    revision_ops.extend(final["ops"])
    revision_ops.extend(
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": "gate-final",
                    "kind": "final_gate",
                    "role": "final_gate",
                    "state": "planned",
                    "base_snapshot_selection": "latest_accepted",
                },
            },
            {
                "op": "create_edge",
                "edge_id": "invariant-to-final",
                "from_node_id": "check-final-invariant-world-final",
                "from_port": "check_result",
                "to_node_id": "gate-final",
                "to_port": "check_result",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            },
        ]
    )
    _, run.events, run.projection = _accepted(run, revision_ops)
    assert not input_bindings_for_node_view(run.projection, "successor-during-revision")

    # The preceding tick may already have leased the reopened worker.
    assert "worker-s-01-t-01" in run.leases
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    assert not input_bindings_for_node_view(run.projection, "successor-test")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")

    unit = next(iter(task_units_view(run.projection).values())).unit
    assert unit.status == "closed" and unit.revision == 2
    bindings = input_bindings_for_node_view(run.projection, "successor-test")
    assert bindings["verification_report"].record_ids == [
        "verification-verifier-s-01-t-01-candidate-s-01-t-01-2"
    ]
    assert input_bindings_for_node_view(build_projection(run.events), "successor-test") == bindings

    assert (
        input_bindings_for_node_view(run.projection, "successor-during-revision")[
            "verification_report"
        ].record_ids
        == bindings["verification_report"].record_ids
    )
    after_ops = deepcopy(ops)
    after_ops[0]["node"]["node_id"] = "successor-after-closure"
    after_ops[1]["edge_id"] = "verifier-successor-after-closure"
    after_ops[1]["to_node_id"] = "successor-after-closure"
    _, run.events, run.projection = _accepted(run, after_ops)
    after_bindings = input_bindings_for_node_view(run.projection, "successor-after-closure")
    assert (
        after_bindings["verification_report"].record_ids
        == bindings["verification_report"].record_ids
    )
    assert (
        input_bindings_for_node_view(build_projection(run.events), "successor-after-closure")
        == after_bindings
    )
    facts = next(
        f
        for f in task_units_view(run.projection).values()
        if f.unit.worker_node_id == "worker-s-01-t-01"
    )
    assert facts.unit.revisions[-1].base_snapshot_id == "snapshot-1-candidate-s-01-t-01-1"
    records = output_record_payloads_view(run.projection)
    check_id = "check-result-check-s-01-t-01-auto_verify-lint-candidate-s-01-t-01-2"
    assert records[check_id].candidate_id == facts.unit.accepted_candidate_id
    assert (
        records[bindings["verification_report"].record_ids[0]].candidate_id
        == facts.unit.accepted_candidate_id
    )
    assert (
        node_payload_view(run.projection, "worker-s-01-t-01")["builder_agent"] == "default-builder"
    )
    assert (
        node_payload_view(run.projection, "verifier-s-01-t-01")["verifier_agent"]
        == "default-verifier"
    )

    leased = run.tick()
    assert "worker-s-02-t-02" in leased
    assert {"successor-test", "successor-during-revision", "successor-after-closure"} <= set(leased)
    assert "check-final-invariant-world-final" not in leased
    assert "gate-final" not in leased
    for node_id in ("successor-test", "successor-during-revision", "successor-after-closure"):
        lease = run.leases.pop(node_id)
        assert lease["base_snapshot_id"] == facts.current_candidate_snapshot_id
        result = run.command(
            "submit_callback", _callback_payload(node_id, lease, len(run.events) - 1, [])
        )
        assert any(event.event_type == "callback_accepted" for event in result.events)
    run.deliver("worker-s-02-t-02")
    assert {"verifier-s-02-t-02", "check-s-02-t-02-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-02-t-02", verdict="pass")
    run.deliver("check-s-02-t-02-auto_verify-lint", verdict="pass")
    final_id = "check-final-invariant-world-final"
    assert final_id in run.tick()
    final_lease = run.leases.pop(final_id)
    second = next(
        f
        for f in task_units_view(run.projection).values()
        if f.unit.worker_node_id == "worker-s-02-t-02"
    )
    result = run.command(
        "submit_callback",
        _callback_payload(
            final_id,
            final_lease,
            len(run.events) - 1,
            [
                _check_record(
                    final_id,
                    second.unit_id,
                    second.unit.current_candidate_id,
                    second.unit.revision,
                    final_lease,
                    "pass",
                )
            ],
        ),
    )
    assert any(event.event_type == "callback_accepted" for event in result.events)
    assert "gate-final" in run.tick()
    gate_lease = run.leases.pop("gate-final")
    decision = run.command(
        "evaluate_final_gate",
        {
            "node_id": "gate-final",
            "lease_id": gate_lease["lease_id"],
            "lease_generation": gate_lease["generation"],
        },
    )
    completion = next(
        event for event in decision.events if event.event_type == "output_record_accepted"
    )
    assert completion.payload["value"]["status"] == "passed", completion.payload
    replayed = build_projection(run.events)
    assert input_bindings_for_node_view(
        replayed, "successor-during-revision"
    ) == input_bindings_for_node_view(run.projection, "successor-during-revision")
    assert task_units_view(replayed) == task_units_view(run.projection)
    replayed_records = output_record_payloads_view(replayed)
    for record_id in (
        facts.unit.accepted_candidate_id,
        check_id,
        bindings["verification_report"].record_ids[0],
    ):
        assert record_id is not None and replayed_records[record_id] == records[record_id]
    assert (
        file_state_records_view(replayed)["file-state-4-candidate-s-01-t-01-2"].snapshot_id
        == facts.current_candidate_snapshot_id
    )
    for node_id in ("worker-s-01-t-01", "verifier-s-01-t-01"):
        assert node_payload_view(replayed, node_id) == node_payload_view(run.projection, node_id)
