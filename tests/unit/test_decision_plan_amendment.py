"""Rework of a rejected decision-v1 batch under a verified plan amendment."""

from __future__ import annotations

from orchestrator.graph import (
    node_payload_view,
)
from tests.unit.decision_plan_harness import DecisionRun, planned_batch


def test_rework_under_a_verified_amendment_replaces_the_rejected_batch_and_completes() -> None:
    run = DecisionRun(task_units=False).start().plan(planned_batch())
    run.release_batch()
    rejected = run.node("effectful_batch", "verifier")
    run.work(run.node("effectful_batch", "worker"))
    run.check(run.node("effectful_batch", "check"))
    run.verify(rejected, "F")
    failure = run.record(rejected, "verification_report")

    added = {"argv": ["sh", "-c", "test -f proof.txt"]}
    planner = run.amend_failed_batch("core", added)
    successor = node_payload_view(run.projection, planner)
    # The rework stays inside the horizon the rejected batch already used.
    assert successor is not None
    assert successor["planning_horizon"] == 1
    assert successor["reliable_plan_remaining_horizons"] == 1

    worker = run.node("corrective_work", "worker")
    corrective = node_payload_view(run.projection, worker)
    assert corrective is not None
    assert corrective["failed_verification_record_id"] == failure.record_id
    run.work(worker)
    candidate = run.record(worker, "candidate")
    rejected_node = node_payload_view(run.projection, rejected)
    assert rejected_node is not None
    assert candidate.supersedes_task_region_id == rejected_node["task_region_id"]

    checks = run.nodes("corrective_work", "check")
    for node_id in checks:
        run.check(node_id)
    receipts = [run.record(node_id, "check_result").value for node_id in checks]
    assert [receipt.command["argv"] for receipt in receipts] == [["true"], added["argv"]]
    run.verify(run.node("corrective_work", "verifier"))
    run.check(run.node("final_acceptance", "check"))
    run.verify(run.node("final_audit", "verifier"))
    assert run.final_gate()[0].payload["value"] == {"status": "passed", "blockers": []}
