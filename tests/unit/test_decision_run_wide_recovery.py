"""Decision-v1 recovery from a failed batch review and then a failed final audit."""

from __future__ import annotations

from orchestrator.graph import (
    CheckResultRecord,
    completion_decision_passed,
    input_bindings_for_node_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
    task_region_snapshot_authority_view,
    task_units_view,
)
from tests.unit.decision_plan_harness import DecisionRun, planned_batch


def test_batch_revises_in_place_and_failed_audit_gets_one_corrective_unit() -> None:
    run = DecisionRun().start().plan(planned_batch())
    run.release_batch()
    worker, check, verifier = (
        run.node("effectful_batch", kind) for kind in ("worker", "check", "verifier")
    )
    run.work(worker)
    run.check(check)
    run.verify(verifier, "F")
    failed_batch = run.record(verifier, "verification_report")
    # The same unit members run again on the rejected batch.
    run.work(worker)
    run.check(check)
    run.verify(verifier)

    run.check(run.node("final_acceptance", "check"))
    first_audit = run.node("final_audit", "verifier")
    run.verify(first_audit, "F")
    failed_audit = run.record(first_audit, "verification_report")
    assert not completion_decision_passed(run.projection)
    (reopened,) = (e for e in run.events if e.event_type == "task_revision_opened")
    assert reopened.payload["source_record_ids"] == [failed_batch.record_id]
    assert failed_audit.task_region_id not in task_units_view(run.projection)

    run.request_correction(run.node("gap_planning", "planner"))
    (corrective,) = (
        e.payload
        for e in run.events
        if e.event_type == "node_created"
        and e.payload.get("kind") == "worker"
        and e.payload.get("semantic_stage") == "corrective_work"
    )
    assert corrective["failed_verification_record_id"] == failed_audit.record_id
    assert corrective["correction_trigger"] == "failed_final_audit"
    records = output_record_payloads_view(run.projection)
    exact_checks = corrective["evidence_check_record_ids"]
    assert exact_checks
    for record_id in exact_checks:
        receipt = records[record_id]
        assert isinstance(receipt, CheckResultRecord) and receipt.value.status == "passed"
    gap = records[corrective["classified_gap_record_id"]]
    assert gap.provenance is not None
    assert set(gap.provenance["evaluated_record_ids"]) == {failed_audit.record_id, *exact_checks}

    corrective_stage = [
        node_id for kind in ("check", "verifier") if (node_id := run.node("corrective_work", kind))
    ]
    run.work(corrective["node_id"])
    run.check(corrective_stage[0])
    run.verify(corrective_stage[1])
    final_check = run.node("final_acceptance", "check")
    run.check(final_check)
    replacement = run.node("final_audit", "verifier")
    run.verify(replacement)
    decision = run.final_gate()[0].payload
    assert decision["value"] == {"status": "passed", "blockers": []}

    replacement_audit = run.record(replacement, "verification_report")
    assert replacement_audit.outcome == "passed"
    corrected = next(
        facts
        for facts in task_units_view(run.projection).values()
        if facts.unit.worker_node_id == corrective["node_id"]
    )
    authority = task_region_snapshot_authority_view(run.projection)[corrected.unit_id]
    assert authority.accepted_snapshot is not None
    corrected_snapshot = authority.accepted_snapshot.snapshot_id
    (audit_lease,) = (
        lease for lease in leases_view(run.projection).values() if lease.node_id == replacement
    )
    assert audit_lease.base_snapshot_id == corrected_snapshot
    (audit_check_id,) = input_bindings_for_node_view(run.projection, replacement)[
        "dynamic_feature_acceptance"
    ].record_ids
    accepted_check = output_record_payloads_view(run.projection)[audit_check_id]
    assert isinstance(accepted_check, CheckResultRecord)
    assert accepted_check.producer_node_id == final_check
    assert accepted_check.value.execution_snapshot_id == corrected_snapshot
    assert corrected.latest_candidate_record_id in replacement_audit.candidate_record_ids
    assert audit_check_id in replacement_audit.evaluated_record_ids
    assert completion_decision_passed(run.projection)
    assert node_payload_view(run.projection, first_audit) is not None
