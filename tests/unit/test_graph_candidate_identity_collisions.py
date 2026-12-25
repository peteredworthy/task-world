"""Candidate records remain distinct from logical IDs in accepted graph history."""

from functools import cache

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    apply_command,
    build_projection,
    input_bindings_for_node_view,
    node_payload_view,
    node_states_view,
    output_record_payloads_view,
    project_final_invariant_blockers,
    reduce_event,
    task_region_snapshot_authority_view,
    task_states_view,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import (
    UnitInvariantOracle,
    UnitRun,
    Verdict,
    _callback_payload,
    _check_record,
    _verification_record,
    _worker_records,
    durable_event,
    member_delivery_payload,
    rejections,
    started_run,
    unit_routine,
)
from tests.unit.test_graph_planner_task_units import _accepted, _horizon_ops

pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize("old_verdict", ["pass", "fail"])
def test_old_record_id_matching_new_logical_id_does_not_decide_new_candidate(
    old_verdict: Verdict,
) -> None:
    run = started_run(steps=1, checks=(), task_units=False)
    worker = next(node_id for node_id in run.states() if node_id.startswith("worker-"))
    verifier = next(node_id for node_id in run.states() if node_id.startswith("verifier-"))
    region = node_payload_view(run.projection, worker)["task_region_id"]

    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    payload = member_delivery_payload(
        run.projection,
        worker,
        lease,
        verdict="pass",
        sequence=1,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["record_id"] = "candidate-new"
    assert not rejections(run.command("submit_callback", payload))

    assert run.tick() == [verifier]
    lease = run.leases.pop(verifier)
    payload = member_delivery_payload(
        run.projection,
        verifier,
        lease,
        verdict=old_verdict,
        sequence=2,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["candidate_id"] = "candidate-new"
    assert not rejections(run.command("submit_callback", payload))
    assert task_states_view(run.projection)[region] == (
        "accepted" if old_verdict == "pass" else "needs_revision"
    )

    implementation = instantiate_horizon_template(
        "implementation_region", region_id=region, candidate_id="candidate-new"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id=region)["ops"]
    emitted, run.events, run.projection = _accepted(run, [*implementation, *validation])
    assert emitted[0].event_type == "graph_patch_accepted"
    new_worker = implementation[0]["node"]["node_id"]
    new_verifier = validation[0]["node"]["node_id"]

    assert new_worker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(new_worker)
    records = _worker_records(new_worker, region, 1, lease, 3, "candidate-new", None)
    records[0]["record_id"] = "distinct-candidate-new-record"
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(new_worker, lease, len(run.events) - 1, records)
        )
    )

    authority = task_region_snapshot_authority_view(run.projection)[region]
    assert node_states_view(run.projection)[new_verifier] == "planned"
    assert authority.current_candidate_snapshot is not None
    assert authority.current_candidate_snapshot.verification_outcome is None
    if old_verdict == "pass":
        assert authority.accepted_snapshot is not None
        assert (
            authority.accepted_snapshot.file_state_record_id
            != authority.current_candidate_snapshot.file_state_record_id
        )
    assert task_states_view(run.projection)[region] == "pending"
    assert task_states_view(build_projection(run.events))[region] == "pending"

    assert new_verifier in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(new_verifier)
    report = _verification_record(
        new_verifier, region, "distinct-candidate-new-record", "REQ-1", "pass"
    )
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(new_verifier, lease, len(run.events) - 1, [report])
        )
    )
    assert task_states_view(run.projection)[region] == "accepted"
    assert task_states_view(build_projection(run.events))[region] == "accepted"


def test_unit_oracle_allows_exact_current_record_and_rejects_stale_record() -> None:
    run = UnitRun(unit_routine(steps=1, checks=()))
    run.after_command.append(UnitInvariantOracle())
    run.start()
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"

    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    payload = member_delivery_payload(
        run.projection,
        worker,
        lease,
        verdict="pass",
        sequence=1,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["record_id"] = "record-old"
    assert not rejections(run.command("submit_callback", payload))
    assert run.tick() == [verifier]
    lease = run.leases.pop(verifier)
    payload = member_delivery_payload(
        run.projection,
        verifier,
        lease,
        verdict="fail",
        sequence=2,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["candidate_id"] = "record-old"
    assert not rejections(run.command("submit_callback", payload))
    assert run.unit_for(worker).unit.revision == 2

    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    payload = member_delivery_payload(
        run.projection,
        worker,
        lease,
        verdict="pass",
        sequence=3,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["record_id"] = "record-current"
    assert not rejections(run.command("submit_callback", payload))
    assert run.tick() == [verifier]
    lease = run.leases[verifier]
    payload = member_delivery_payload(
        run.projection,
        verifier,
        lease,
        verdict="pass",
        sequence=4,
        observed_graph_position=len(run.events) - 1,
    )
    payload["payload"]["output_records"][0]["candidate_id"] = "record-old"
    assert rejections(run.command("submit_callback", payload))
    assert run.unit_for(worker).unit.status == "open"

    payload["payload"]["output_records"][0]["candidate_id"] = "record-current"
    assert not rejections(run.command("submit_callback", payload))
    assert run.unit_for(worker).unit.status == "closed"


def _apply_patch(run: UnitRun, ops: list[dict], *, proposer: str, patch_id: str) -> None:
    emitted = apply_command(
        run.projection,
        run.events,
        "submit_patch",
        {"patch_id": patch_id, "base_graph_position": len(run.events) - 1, "ops": ops},
        PatchCommandContext(
            run_id=run.run_id,
            current_graph_position=len(run.events) - 1,
            proposed_by_node_id=proposer,
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        run.clock,
        run.ids,
    )
    assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
    for event in emitted:
        event = durable_event(event, len(run.events))
        run.projection = reduce_event(run.projection, event, enforce_relationships=True)
        run.events.append(event)


def _edge(
    edge_id: str, source: str, source_port: str, target: str, target_port: str, selector: dict
) -> dict:
    return {
        "op": "create_edge",
        "edge_id": edge_id,
        "from_node_id": source,
        "from_port": source_port,
        "to_node_id": target,
        "to_port": target_port,
        "required": True,
        "accepted_record_selector": selector,
    }


@pytest.mark.parametrize("bind_time", ["before", "after"])
@pytest.mark.parametrize("candidate_reference", ["record", "logical"])
def test_final_audit_binds_only_the_closed_units_current_candidate(
    bind_time: str, candidate_reference: str
) -> None:
    """A record/logical-ID collision cannot hide the accepted revision or expose an older one."""
    run = started_run(steps=1, checks=("lint",))
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check = next(node for node in run.states() if node.startswith("check-"))
    unit_id = run.unit_for(worker).unit_id
    # In the record-reference case, the old record's ID intentionally equals
    # the next revision's logical ID. A logical reference to that colliding ID
    # is itself rejected at callback admission, so its case uses distinct IDs.
    stale_record_id = (
        "candidate-s-01-t-01-2" if candidate_reference == "record" else "candidate-record-old"
    )
    accepted_record_id = "candidate-record-current"

    def submit_worker(record_id: str) -> None:
        assert worker in run.tick(base_snapshot_id="baseline")
        lease = run.leases.pop(worker)
        unit = run.unit_for(worker).unit
        records = _worker_records(
            worker, unit_id, unit.revision, lease, len(run.events), unit.current_candidate_id, None
        )
        records[0]["record_id"] = record_id
        assert not rejections(
            run.command(
                "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
            )
        )

    def submit_evaluators(reference: str, revision: int, verdict: Verdict) -> tuple[str, str]:
        scheduled = run.tick(base_snapshot_id="baseline")
        assert {check, verifier} <= set(scheduled)
        check_lease = run.leases.pop(check)
        check_record = _check_record(check, unit_id, reference, revision, check_lease, "pass")
        assert not rejections(
            run.command(
                "submit_callback",
                _callback_payload(check, check_lease, len(run.events) - 1, [check_record]),
            )
        )
        verifier_lease = run.leases.pop(verifier)
        report = _verification_record(verifier, unit_id, reference, "REQ-1", verdict)
        assert not rejections(
            run.command(
                "submit_callback",
                _callback_payload(verifier, verifier_lease, len(run.events) - 1, [report]),
            )
        )
        return str(report["record_id"]), str(check_record["record_id"])

    submit_worker(stale_record_id)
    stale_report, stale_check = submit_evaluators(stale_record_id, 1, "fail")
    assert run.unit_for(worker).unit.revision == 2
    accepted_reference = (
        accepted_record_id if candidate_reference == "record" else "candidate-s-01-t-01-2"
    )
    accepted_report = f"verification-{verifier}-{accepted_reference}"
    accepted_check = f"check-result-{check}-{accepted_reference}"

    def add_audits() -> None:
        ops: list[dict] = []
        for label, report_id, check_id in (
            ("accepted", accepted_report, accepted_check),
            ("stale", stale_report, stale_check),
        ):
            audit = f"audit-{label}"
            ops.extend(
                [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": audit,
                            "kind": "verifier",
                            "role": "verifier",
                            "semantic_stage": "final_audit",
                            "state": "planned",
                            "base_snapshot_selection": "latest_accepted",
                            "inputs": [
                                {
                                    "port": "verification_report_batch_1",
                                    "direction": "input",
                                    "schema": "VerificationReport",
                                    "required": True,
                                },
                                {
                                    "port": "dynamic_feature_acceptance",
                                    "direction": "input",
                                    "schema": "CheckResult",
                                    "required": True,
                                },
                                {
                                    "port": "requirement_1",
                                    "direction": "input",
                                    "schema": "RequirementRecord",
                                    "required": True,
                                },
                            ],
                        },
                    },
                    _edge(
                        f"report-{label}",
                        verifier,
                        "verification_report",
                        audit,
                        "verification_report_batch_1",
                        {
                            "record_id": report_id,
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                        },
                    ),
                    _edge(
                        f"check-{label}",
                        check,
                        "check_result",
                        audit,
                        "dynamic_feature_acceptance",
                        {
                            "record_id": check_id,
                            "record_type": "check_result",
                            "schema": "CheckResult",
                        },
                    ),
                    _edge(
                        f"requirement-{label}",
                        "requirement-s-01-t-01-req-1",
                        "requirement",
                        audit,
                        "requirement_1",
                        {"record_type": "requirement_record", "schema": "RequirementRecord"},
                    ),
                ]
            )
        _apply_patch(run, ops, proposer="planner-test", patch_id=f"audits-{bind_time}")

    if bind_time == "before":
        add_audits()
    submit_worker(accepted_record_id)
    scheduled = run.tick(base_snapshot_id="baseline")
    assert {check, verifier} <= set(scheduled)
    check_lease = run.leases.pop(check)
    check_record = _check_record(check, unit_id, accepted_reference, 2, check_lease, "pass")
    check_record["record_id"] = accepted_check
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(check, check_lease, len(run.events) - 1, [check_record]),
        )
    )
    verifier_lease = run.leases.pop(verifier)
    report = _verification_record(verifier, unit_id, accepted_reference, "REQ-1", "pass")
    report["record_id"] = accepted_report
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(verifier, verifier_lease, len(run.events) - 1, [report]),
        )
    )
    assert run.unit_for(worker).unit.status == "closed"
    if bind_time == "after":
        add_audits()

    bindings = input_bindings_for_node_view(run.projection, "audit-accepted")
    assert bindings["verification_report_batch_1"].record_ids == [accepted_report]
    assert bindings["dynamic_feature_acceptance"].record_ids == [accepted_check]
    stale_bindings = input_bindings_for_node_view(run.projection, "audit-stale")
    assert "verification_report_batch_1" not in stale_bindings
    assert "dynamic_feature_acceptance" not in stale_bindings
    scheduled = run.tick(base_snapshot_id="baseline")
    assert "audit-accepted" in scheduled
    assert "audit-stale" not in scheduled
    assert build_projection(run.events) == run.projection


@cache
def _unit_run_with_audit_gap(candidate_reference: str) -> tuple[UnitRun, str, str, str, str, str]:
    """Return a run whose final audit failed, leased to its gap planner. Fork it before use."""
    run = started_run(steps=1, checks=("lint",))
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check = next(node for node in run.states() if node.startswith("check-"))
    facts = run.unit_for(worker)
    unit_id = facts.unit_id
    logical_id = facts.unit.current_candidate_id
    record_id = "record-distinct"
    candidate = record_id if candidate_reference == "record" else logical_id

    assert worker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(worker)
    worker_records = _worker_records(worker, unit_id, 1, lease, 1, logical_id, None)
    worker_records[0]["record_id"] = record_id
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, worker_records)
        )
    )
    snapshot_id = str(worker_records[1]["snapshot_id"])
    assert {check, verifier} <= set(run.tick(base_snapshot_id="baseline"))
    lease = run.leases.pop(check)
    check_record = _check_record(check, unit_id, candidate, 1, lease, "pass")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(check, lease, len(run.events) - 1, [check_record])
        )
    )
    lease = run.leases.pop(verifier)
    passed_report = _verification_record(verifier, unit_id, candidate, "REQ-1", "pass")
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(verifier, lease, len(run.events) - 1, [passed_report]),
        )
    )
    assert run.unit_for(worker).unit.status == "closed"
    check_id = str(check_record["record_id"])
    passed_id = str(passed_report["record_id"])

    audit = "audit-final"
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": audit,
                    "kind": "verifier",
                    "role": "verifier",
                    "semantic_stage": "final_audit",
                    "state": "planned",
                    "base_snapshot_selection": "latest_accepted",
                    "inputs": [
                        {
                            "port": "verification_report_batch_1",
                            "direction": "input",
                            "schema": "VerificationReport",
                            "required": True,
                        },
                        {
                            "port": "dynamic_feature_acceptance",
                            "direction": "input",
                            "schema": "CheckResult",
                            "required": True,
                        },
                        {
                            "port": "requirement_1",
                            "direction": "input",
                            "schema": "RequirementRecord",
                            "required": True,
                        },
                    ],
                },
            },
            _edge(
                "audit-report",
                verifier,
                "verification_report",
                audit,
                "verification_report_batch_1",
                {
                    "record_id": passed_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            ),
            _edge(
                "audit-check",
                check,
                "check_result",
                audit,
                "dynamic_feature_acceptance",
                {"record_id": check_id, "record_type": "check_result", "schema": "CheckResult"},
            ),
            _edge(
                "audit-requirement",
                "requirement-s-01-t-01-req-1",
                "requirement",
                audit,
                "requirement_1",
                {"record_type": "requirement_record", "schema": "RequirementRecord"},
            ),
        ],
        proposer="planner-test",
        patch_id="audit",
    )
    assert audit in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(audit)
    failed_report = _verification_record(audit, "audit-region", candidate, "REQ-1", "fail")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(audit, lease, len(run.events) - 1, [failed_report])
        )
    )
    failed_id = str(failed_report["record_id"])
    audited = output_record_payloads_view(run.projection)[failed_id]
    assert audited.candidate_record_ids == [record_id]

    gap_ops = instantiate_horizon_template("gap_analysis_region", region_id="audit")["ops"]
    gap_ops[0]["node"]["base_snapshot_selection"] = "latest_accepted"
    gap_ops[1]["from_node_id"] = audit
    _apply_patch(run, gap_ops, proposer="planner-test", patch_id="audit-gap")
    gap = "planner-gap-audit"
    assert gap in run.tick(base_snapshot_id="baseline")
    return run, candidate, snapshot_id, passed_id, check_id, failed_id


@pytest.mark.parametrize("candidate_reference", ["record", "logical"])
@pytest.mark.parametrize("foreign_stamp", [False, True])
def test_current_unit_audit_correction_uses_only_its_exact_accepted_snapshot(
    candidate_reference: str, foreign_stamp: bool
) -> None:
    """An accepted current unit can recover an authenticated run-wide audit failure."""
    started, candidate, snapshot_id, passed_id, check_id, failed_id = _unit_run_with_audit_gap(
        candidate_reference
    )
    run = started.fork()
    check = next(node for node in run.states() if node.startswith("check-"))
    unit_id = run.unit_for("worker-s-01-t-01").unit_id
    audit, gap = "audit-final", "planner-gap-audit"
    lease = run.leases[gap]
    gap_id = "classified-gap-" + lease["execution_id"]
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="fix", candidate_id="candidate-fix"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id="fix")["ops"]
    fixworker = implementation[0]["node"]["node_id"]
    implementation[0]["node"].update(
        semantic_stage="corrective_work",
        base_snapshot_selection="rejected_candidate",
        base_snapshot_candidate_id=candidate,
        failed_candidate_id=candidate,
        failed_verification_record_id=failed_id,
        declared_batch_id="batch-1",
        correction_trigger="failed_final_audit",
        evidence_check_record_ids=[check_id],
        failed_check_record_ids=[],
        classified_gap_record_id=gap_id,
    )
    if foreign_stamp:
        implementation[0]["node"]["recovery_of_record_id"] = passed_id
    validation[0]["node"].update(
        semantic_stage="corrective_work",
        failed_candidate_id=candidate,
        declared_batch_id="batch-1",
        base_snapshot_selection="candidate_under_test",
    )
    _apply_patch(
        run,
        [
            *implementation,
            *validation,
            _edge(
                "failed-report-to-fix",
                audit,
                "verification_report",
                fixworker,
                "verification_report",
                {
                    "record_id": failed_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            ),
            _edge(
                "check-to-fix",
                check,
                "check_result",
                fixworker,
                "check_result",
                {
                    "record_id": check_id,
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
            _edge(
                "gap-to-fix",
                gap,
                "classified_gap",
                fixworker,
                "classified_gap",
                {
                    "record_id": gap_id,
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                    "classification": "corrective_work_required",
                },
            ),
        ],
        proposer=gap,
        patch_id="correction",
    )
    gap_record = {
        "record_id": gap_id,
        "record_kind": "output",
        "record_type": "classified_gap",
        "producer_node_id": gap,
        "port": "classified_gap",
        "schema": "GapClassification",
        "value": {
            "milestone_kind": "gap_analysis",
            "classification": "corrective_work_required",
            "source": "accepted_gap_planner_patch",
            "task_region_id": unit_id,
            "attempt_number": 1,
        },
        "provenance": {"evaluated_record_ids": [failed_id, check_id]},
    }
    run.leases.pop(gap)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(gap, lease, len(run.events) - 1, [gap_record])
        )
    )

    scheduled = run.tick(base_snapshot_id="baseline")
    if foreign_stamp:
        assert fixworker not in scheduled
    else:
        assert fixworker in scheduled
        assert run.leases[fixworker]["base_snapshot_id"] == snapshot_id
    assert build_projection(run.events) == run.projection


def _legacy_candidate_region(run: UnitRun, region: str, verdict: Verdict) -> str:
    implementation = instantiate_horizon_template(
        "implementation_region", region_id=region, candidate_id="candidate-shared"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id=region)["ops"]
    _apply_patch(run, [*implementation, *validation], proposer="planner-test", patch_id=region)
    worker = f"worker-implementation-{region}"
    verifier = f"verifier-validation-{region}"
    assert worker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(worker)
    records = _worker_records(worker, region, 1, lease, len(run.events), "candidate-shared", None)
    records[0]["record_id"] = f"record-{region}"
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
        )
    )
    assert verifier in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(verifier)
    report = _verification_record(verifier, region, f"record-{region}", "REQ-1", verdict)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(verifier, lease, len(run.events) - 1, [report])
        )
    )
    return str(report["record_id"])


def _started_legacy_run() -> UnitRun:
    run = started_run(steps=1, checks=(), task_units=False)
    assert run.tick() == ["worker-s-01-t-01"]
    assert not rejections(run.deliver("worker-s-01-t-01"))
    assert run.tick() == ["verifier-s-01-t-01"]
    assert not rejections(run.deliver("verifier-s-01-t-01"))
    return run


@pytest.mark.parametrize(("old_region", "new_region"), [("new", "old"), ("old", "new")])
def test_bound_evaluators_lease_exact_candidate_snapshot_when_logical_id_is_reused(
    old_region: str, new_region: str
) -> None:
    """A check and verifier must evaluate the record bound to them, not an older tree."""
    run = _started_legacy_run()
    _legacy_candidate_region(run, old_region, "fail")
    implementation = instantiate_horizon_template(
        "implementation_region", region_id=new_region, candidate_id="candidate-shared"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id=new_region)["ops"]
    validation[0]["node"]["base_snapshot_selection"] = "candidate_under_test"
    worker = f"worker-implementation-{new_region}"
    verifier = f"verifier-validation-{new_region}"
    check = f"check-{new_region}"
    candidate_record_id = f"record-{new_region}"
    _apply_patch(
        run,
        [
            *implementation,
            *validation,
            {
                "op": "create_node",
                "node": {
                    "node_id": check,
                    "kind": "check",
                    "role": "batch_check",
                    "state": "planned",
                    "task_region_id": new_region,
                    "base_snapshot_selection": "candidate_under_test",
                    "command_definition": {"argv": ["true"]},
                },
            },
            _edge(
                f"candidate-to-check-{new_region}",
                worker,
                "candidate",
                check,
                "candidate_under_test",
                {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                    "record_id": candidate_record_id,
                },
            ),
        ],
        proposer="planner-test",
        patch_id=f"evaluators-{new_region}",
    )
    assert worker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(worker)
    records = _worker_records(
        worker, new_region, 1, lease, len(run.events), "candidate-shared", None
    )
    records[0]["record_id"] = candidate_record_id
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
        )
    )
    expected_snapshot = records[1]["snapshot_id"]
    old_snapshot = (
        task_region_snapshot_authority_view(run.projection)[old_region]
        .rejected_snapshots[0]
        .snapshot_id
    )
    assert old_snapshot != expected_snapshot
    assert build_projection(run.events) == run.projection

    scheduled = run.tick(base_snapshot_id="baseline")
    for evaluator in (verifier, check):
        assert evaluator in scheduled
        assert input_bindings_for_node_view(run.projection, evaluator)[
            "candidate_under_test"
        ].record_ids == [candidate_record_id]
        assert run.leases[evaluator]["base_snapshot_id"] == expected_snapshot


@pytest.mark.parametrize(
    "file_states",
    [
        "same-tree",
        "stamped-same-tree",
        "stamped-first",
        "stamped-second",
        "partial-ref",
        "partial-commit",
        "partial-tree",
        "partial-empty",
        "partial-first",
        "partial-conflicting-ref",
        "partial-conflicting-commit",
        "partial-conflicting-tree",
        "conflicting-tree",
        "conflicting-commit",
        "ambiguous-trees",
    ],
)
def test_bound_evaluators_require_one_safe_snapshot_across_candidate_file_states(
    file_states: str,
) -> None:
    """Multiple receipts must agree on snapshot and Git authority before leasing."""
    run = started_run(steps=1, task_units=False)
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check = next(node_id for node_id in run.states() if node_id.startswith("check-"))
    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    region = node_payload_view(run.projection, worker)["task_region_id"]
    records = _worker_records(worker, region, 1, lease, 1, "candidate-1", None)
    git = {
        "ref": f"refs/orchestrator/snapshots/{records[1]['snapshot_id']}",
        "commit_sha": "a" * 40,
        "tree_sha": "b" * 40,
    }
    if file_states in {
        "stamped-same-tree",
        "stamped-first",
        "partial-ref",
        "partial-commit",
        "partial-tree",
        "partial-empty",
        "partial-conflicting-ref",
        "partial-conflicting-commit",
        "partial-conflicting-tree",
        "conflicting-tree",
        "conflicting-commit",
    }:
        records[1]["git"] = git
    second = dict(records[1])
    second["record_id"] = "second-file-state"
    if file_states == "stamped-first":
        second.pop("git")
    if file_states == "stamped-second":
        second["git"] = git
    if file_states == "partial-ref":
        second["git"] = {"ref": git["ref"]}
    if file_states == "partial-commit":
        second["git"] = {"commit_sha": git["commit_sha"]}
    if file_states == "partial-tree":
        second["git"] = {"tree_sha": git["tree_sha"]}
    if file_states == "partial-empty":
        second["git"] = {}
    if file_states == "partial-first":
        records[1]["git"] = {"commit_sha": git["commit_sha"]}
        second["git"] = git
    if file_states == "partial-conflicting-ref":
        second["git"] = {"ref": "refs/orchestrator/snapshots/other"}
    if file_states == "partial-conflicting-commit":
        second["git"] = {"commit_sha": "d" * 40}
    if file_states == "partial-conflicting-tree":
        second["git"] = {"tree_sha": "c" * 40}
    if file_states == "ambiguous-trees":
        second["snapshot_id"] = "another-snapshot"
    if file_states == "conflicting-tree":
        second["git"] = {**records[1]["git"], "tree_sha": "c" * 40}
    if file_states == "conflicting-commit":
        second["git"] = {**records[1]["git"], "commit_sha": "d" * 40}
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(worker, lease, len(run.events) - 1, [*records, second]),
        )
    )
    candidate = output_record_payloads_view(run.projection)["candidate-1"]
    assert set(candidate.file_state_record_ids) == {records[1]["record_id"], "second-file-state"}
    scheduled = run.tick(base_snapshot_id="baseline")
    if file_states in {
        "same-tree",
        "stamped-same-tree",
        "stamped-first",
        "stamped-second",
        "partial-ref",
        "partial-commit",
        "partial-tree",
        "partial-empty",
        "partial-first",
    }:
        assert verifier in scheduled and check in scheduled
        assert run.leases[verifier]["base_snapshot_id"] == records[1]["snapshot_id"]
        assert run.leases[check]["base_snapshot_id"] == records[1]["snapshot_id"]
        if file_states != "same-tree":
            assert (
                run.leases[check]["resource_claims"][0]["snapshot_id"] == records[1]["snapshot_id"]
            )
    else:
        assert verifier not in scheduled and check not in scheduled


def test_bound_verifier_does_not_lease_compromised_candidate_snapshot() -> None:
    """A gatekeeper cleanup request removes a cited tree from lease authority."""
    run = started_run(steps=1, checks=(), task_units=False)
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    region = node_payload_view(run.projection, worker)["task_region_id"]
    records = _worker_records(worker, region, 1, lease, 1, "candidate-1", None)
    entry = {
        "path": "secret.txt",
        "source": "untracked",
        "classification": "unknown_untracked",
        "matched_rule": "unmatched_untracked",
        "needs_gatekeeper": True,
        "size_bytes": 42,
    }
    records[1]["classifications"] = [entry]
    records[1]["residue"] = [entry]
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
        )
    )
    result = run.command(
        "record_gatekeeper_verdicts",
        {
            "file_state_record_id": records[1]["record_id"],
            "execution_id": lease["execution_id"],
            "verdicts": [
                {
                    "path": "secret.txt",
                    "classification": "secret",
                    "confidence": 0.9,
                    "rationale": "secret content",
                    "model_id": "scripted-gatekeeper",
                }
            ],
        },
    )
    assert any(event.event_type == "cleanup_requested" for event in result.events)
    assert verifier not in run.tick(base_snapshot_id="baseline")


def test_bound_verifier_uses_historical_nested_candidate_file_state_citation() -> None:
    """Replay keeps historical candidates whose file-state IDs live in value."""
    run = started_run(steps=1, checks=(), task_units=False)
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    assert run.tick() == [worker]
    lease = run.leases.pop(worker)
    region = node_payload_view(run.projection, worker)["task_region_id"]
    records = _worker_records(worker, region, 1, lease, 1, "candidate-1", None)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
        )
    )
    for index, event in enumerate(run.events):
        if event.event_type == "output_record_accepted" and event.payload.get("record_id") == (
            "candidate-1"
        ):
            payload = dict(event.payload)
            payload.pop("file_state_record_id", None)
            payload.pop("file_state_record_ids", None)
            assert payload["value"]["file_state_record_ids"] == [records[1]["record_id"]]
            run.events[index] = event.model_copy(update={"payload": payload})
            break
    else:
        raise AssertionError("the worker candidate was not accepted")
    run.projection = build_projection(run.events)
    assert verifier in run.tick(base_snapshot_id="baseline")
    assert run.leases[verifier]["base_snapshot_id"] == records[1]["snapshot_id"]


@pytest.mark.parametrize("second_rejection", [False, True], ids=["unique", "ambiguous"])
def test_legacy_rejected_candidate_requires_one_matching_tree(second_rejection: bool) -> None:
    run = _started_legacy_run()
    _legacy_candidate_region(run, "old", "fail")
    if second_rejection:
        _legacy_candidate_region(run, "new", "fail")
    authority = task_region_snapshot_authority_view(run.projection)
    expected = authority["old"].rejected_snapshots[0].snapshot_id
    worker = instantiate_horizon_template(
        "implementation_region", region_id="continuation", candidate_id="candidate-continuation"
    )["ops"][0]
    worker["node"].update(
        base_snapshot_selection="rejected_candidate", base_snapshot_candidate_id="candidate-shared"
    )
    _apply_patch(run, [worker], proposer="planner-test", patch_id="continuation")
    worker_id = "worker-implementation-continuation"
    scheduled = run.tick(base_snapshot_id="baseline")
    if second_rejection:
        assert worker_id not in scheduled
        assert worker_id not in run.leases
    else:
        assert worker_id in scheduled
        assert run.leases[worker_id]["base_snapshot_id"] == expected


@cache
def _legacy_run_with_audit_gap(candidate_ref: str) -> tuple[UnitRun, str, str, str, str]:
    """Return a run whose final audit failed, leased to its gap planner. Fork it before use."""
    run = _started_legacy_run()
    old_report = _legacy_candidate_region(run, "old", "fail")
    new_report = _legacy_candidate_region(run, "new", "pass")
    authorities = task_region_snapshot_authority_view(run.projection)
    rejected = authorities["old"].rejected_snapshots[0]
    accepted = authorities["new"].accepted_snapshot
    assert accepted is not None
    assert rejected.candidate_id == accepted.candidate_id == "candidate-shared"
    assert rejected.snapshot_id != accepted.snapshot_id

    check = "check-new-acceptance"
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": check,
                    "kind": "check",
                    "role": "batch_check",
                    "state": "planned",
                    "task_region_id": "new",
                    "base_snapshot_selection": "candidate_under_test",
                    "command_definition": {"argv": ["true"]},
                },
            },
            _edge(
                "candidate-to-new-check",
                "worker-implementation-new",
                "candidate",
                check,
                "candidate_under_test",
                {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                    "record_id": "record-new",
                },
            ),
        ],
        proposer="planner-test",
        patch_id="acceptance-check",
    )
    assert check in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(check)
    check_record = _check_record(check, "new", candidate_ref, 1, lease, "pass")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(check, lease, len(run.events) - 1, [check_record])
        )
    )
    check_id = str(check_record["record_id"])

    audit = "audit-final"
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": audit,
                    "kind": "verifier",
                    "role": "verifier",
                    "semantic_stage": "final_audit",
                    "state": "planned",
                    "task_region_id": "audit-region",
                    "base_snapshot_selection": "latest_accepted",
                    "inputs": [
                        {
                            "port": "verification_report_batch_1",
                            "direction": "input",
                            "schema": "VerificationReport",
                            "required": True,
                        },
                        {
                            "port": "requirement_1",
                            "direction": "input",
                            "schema": "RequirementRecord",
                            "required": True,
                        },
                        {
                            "port": "dynamic_feature_acceptance",
                            "direction": "input",
                            "schema": "CheckResult",
                            "required": True,
                        },
                    ],
                },
            },
            _edge(
                "audit-report",
                "verifier-validation-new",
                "verification_report",
                audit,
                "verification_report_batch_1",
                {
                    "record_id": new_report,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            ),
            _edge(
                "audit-requirement",
                "requirement-s-01-t-01-req-1",
                "requirement",
                audit,
                "requirement_1",
                {"record_type": "requirement_record", "schema": "RequirementRecord"},
            ),
            _edge(
                "audit-check",
                check,
                "check_result",
                audit,
                "dynamic_feature_acceptance",
                {
                    "record_id": check_id,
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
        ],
        proposer="planner-test",
        patch_id="audit",
    )
    assert audit in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(audit)
    report = _verification_record(audit, "audit-region", candidate_ref, "REQ-1", "fail")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(audit, lease, len(run.events) - 1, [report])
        )
    )
    audit_id = str(report["record_id"])
    audited = output_record_payloads_view(run.projection)[audit_id]
    assert audited.candidate_record_ids == ["record-new"]
    assert audited.file_state_record_ids == [accepted.file_state_record_id]

    gap_ops = instantiate_horizon_template("gap_analysis_region", region_id="audit")["ops"]
    gap_ops[0]["node"]["base_snapshot_selection"] = "latest_accepted"
    gap_ops[1]["from_node_id"] = audit
    _apply_patch(run, gap_ops, proposer="planner-test", patch_id="audit-gap")
    gap = "planner-gap-audit"
    assert gap in run.tick(base_snapshot_id="baseline")
    return run, accepted.snapshot_id, old_report, check_id, audit_id


@pytest.mark.parametrize(
    "candidate_ref", ["candidate-shared", "record-new"], ids=["logical", "record"]
)
@pytest.mark.parametrize("foreign_stamp", [False, True], ids=["unstamped", "foreign-stamp"])
def test_legacy_audit_correction_uses_exact_accepted_tree(
    candidate_ref: str, foreign_stamp: bool
) -> None:
    """A shared logical ID does not authorize a different region's snapshot."""
    started, snapshot_id, old_report, check_id, audit_id = _legacy_run_with_audit_gap(candidate_ref)
    run = started.fork()
    check, audit, gap = "check-new-acceptance", "audit-final", "planner-gap-audit"
    lease = run.leases[gap]
    gap_id = "classified-gap-" + lease["execution_id"]
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="fix", candidate_id="candidate-fix"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id="fix")["ops"]
    fixworker = implementation[0]["node"]["node_id"]
    implementation[0]["node"].update(
        semantic_stage="corrective_work",
        base_snapshot_selection="rejected_candidate",
        base_snapshot_candidate_id=candidate_ref,
        failed_candidate_id=candidate_ref,
        failed_verification_record_id=audit_id,
        declared_batch_id="batch-1",
        correction_trigger="failed_final_audit",
        evidence_check_record_ids=[check_id],
        failed_check_record_ids=[],
        classified_gap_record_id=gap_id,
    )
    if foreign_stamp:
        implementation[0]["node"]["recovery_of_record_id"] = old_report
    validation[0]["node"].update(
        semantic_stage="corrective_work",
        failed_candidate_id=candidate_ref,
        declared_batch_id="batch-1",
        base_snapshot_selection="candidate_under_test",
    )
    _apply_patch(
        run,
        [
            *implementation,
            *validation,
            _edge(
                "failed-report-to-fix",
                audit,
                "verification_report",
                fixworker,
                "verification_report",
                {
                    "record_id": audit_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            ),
            _edge(
                "check-to-fix",
                check,
                "check_result",
                fixworker,
                "check_result",
                {
                    "record_id": check_id,
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
            _edge(
                "gap-to-fix",
                gap,
                "classified_gap",
                fixworker,
                "classified_gap",
                {
                    "record_id": gap_id,
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                    "classification": "corrective_work_required",
                },
            ),
        ],
        proposer=gap,
        patch_id="correction",
    )
    gap_record = {
        "record_id": gap_id,
        "record_kind": "output",
        "record_type": "classified_gap",
        "producer_node_id": gap,
        "port": "classified_gap",
        "schema": "GapClassification",
        "value": {
            "milestone_kind": "gap_analysis",
            "classification": "corrective_work_required",
            "source": "accepted_gap_planner_patch",
            "task_region_id": "new",
            "attempt_number": 1,
        },
        "provenance": {"evaluated_record_ids": [audit_id, check_id]},
    }
    run.leases.pop(gap)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(gap, lease, len(run.events) - 1, [gap_record])
        )
    )

    # Generic legacy work has no controller stamp; its exact accepted audit,
    # check and gap evidence identify the accepted tree instead.
    scheduled = run.tick(base_snapshot_id="baseline")
    if foreign_stamp:
        assert fixworker not in scheduled
        assert fixworker not in run.leases
    else:
        assert "recovery_of_record_id" not in node_payload_view(run.projection, fixworker)
        assert fixworker in scheduled
        assert run.leases[fixworker]["base_snapshot_id"] == snapshot_id


def test_corrective_candidate_record_id_closes_its_recovery_region() -> None:
    run = started_run(steps=1, checks=(), task_units=False)
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    assert run.tick() == [worker]
    assert not rejections(run.deliver(worker))
    assert run.tick() == [verifier]
    assert not rejections(run.deliver(verifier))

    ops = _horizon_ops()
    ops[1]["node"]["inputs"] = [
        {"port": "check_result", "direction": "input", "schema": "CheckResult", "required": True},
        {
            "port": "candidate_under_test",
            "direction": "input",
            "schema": "ImplementationCandidate",
            "required": True,
        },
    ]
    ops.append(
        _edge(
            "check-to-verifier",
            "check-region-new",
            "check_result",
            "verifier-validation-region-new",
            "check_result",
            {"record_type": "check_result", "schema": "CheckResult", "status": "failed"},
        )
    )
    _apply_patch(run, ops, proposer="planner-test", patch_id="original-batch")
    old_worker = "worker-implementation-region-new"
    old_check = "check-region-new"
    old_verifier = "verifier-validation-region-new"
    scheduled = run.tick(base_snapshot_id="baseline")
    assert scheduled == [old_worker], (
        run.states(),
        [(e.event_type, e.payload) for e in run.events[-10:]],
    )
    lease = run.leases.pop(old_worker)
    records = _worker_records(old_worker, "region-new", 1, lease, 1, "candidate-new", None)
    # The old record ID also collides with the correction's logical ID.
    records[0]["record_id"] = "candidate-fixed"
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(old_worker, lease, len(run.events) - 1, records)
        )
    )
    assert run.tick(base_snapshot_id="baseline") == [old_check]
    assert not rejections(run.deliver(old_check, verdict="fail"))
    assert run.tick(base_snapshot_id="baseline") == [old_verifier]
    lease = run.leases.pop(old_verifier)
    report = _verification_record(old_verifier, "region-new", "candidate-new", "REQ-1", "fail")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(old_verifier, lease, len(run.events) - 1, [report])
        )
    )
    outputs = output_record_payloads_view(run.projection)
    report_id = report["record_id"]
    failed_check = next(
        record for record in outputs.values() if record.producer_node_id == old_check
    )
    assert run.tick(base_snapshot_id="baseline")
    planner = next(node for node in run.leases if node.startswith("planner-recover"))
    lease = run.leases[planner]
    gap_id = "classified-gap-" + lease["execution_id"]

    implementation = instantiate_horizon_template(
        "implementation_region", region_id="fix", candidate_id="candidate-fixed"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id="fix")["ops"]
    fixworker = implementation[0]["node"]["node_id"]
    fixverifier = validation[0]["node"]["node_id"]
    implementation[0]["node"].update(
        {
            "semantic_stage": "corrective_work",
            "base_snapshot_selection": "rejected_candidate",
            "failed_verification_record_id": report_id,
            "failed_candidate_id": "candidate-new",
            "base_snapshot_candidate_id": "candidate-new",
            "declared_batch_id": "batch-1",
            "failed_check_record_ids": [failed_check.record_id],
            "classified_gap_record_id": gap_id,
        }
    )
    validation[0]["node"].update(
        {
            "semantic_stage": "corrective_work",
            "failed_candidate_id": "candidate-new",
            "declared_batch_id": "batch-1",
            "base_snapshot_selection": "candidate_under_test",
        }
    )
    ops = [
        *implementation,
        *validation,
        _edge(
            "failed-report-to-fix",
            old_verifier,
            "verification_report",
            fixworker,
            "verification_report",
            {
                "record_id": report_id,
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "failed",
            },
        ),
        _edge(
            "failed-check-to-fix",
            old_check,
            "check_result",
            fixworker,
            "check_result",
            {
                "record_id": failed_check.record_id,
                "record_type": "check_result",
                "schema": "CheckResult",
                "status": "failed",
            },
        ),
        _edge(
            "gap-to-fix",
            planner,
            "classified_gap",
            fixworker,
            "classified_gap",
            {
                "record_id": gap_id,
                "record_type": "gap_classification",
                "schema": "GapClassification",
                "classification": "corrective_work_required",
            },
        ),
    ]
    _apply_patch(run, ops, proposer=planner, patch_id="correction")
    gap = {
        "record_id": gap_id,
        "record_kind": "output",
        "record_type": "classified_gap",
        "producer_node_id": planner,
        "port": "classified_gap",
        "schema": "GapClassification",
        "value": {
            "milestone_kind": "gap_analysis",
            "classification": "corrective_work_required",
            "source": "accepted_gap_planner_patch",
            "task_region_id": "region-new",
            "attempt_number": 1,
        },
        "provenance": {"evaluated_record_ids": [report_id, failed_check.record_id]},
    }
    run.leases.pop(planner)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(planner, lease, len(run.events) - 1, [gap])
        )
    )
    assert fixworker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(fixworker)
    records = _worker_records(fixworker, "fix", 1, lease, 2, "candidate-fixed", None)
    records[0]["record_id"] = "record-fixed-candidate"
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(fixworker, lease, len(run.events) - 1, records)
        )
    )
    assert fixverifier in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(fixverifier)
    fixed_report = _verification_record(fixverifier, "fix", "candidate-fixed", "REQ-1", "pass")
    ambiguous = _callback_payload(fixverifier, lease, len(run.events) - 1, [fixed_report])
    ambiguous["idempotency_key"] += "-ambiguous"
    assert rejections(run.command("submit_callback", ambiguous))

    fixed_report["candidate_id"] = "record-fixed-candidate"
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(fixverifier, lease, len(run.events) - 1, [fixed_report]),
        )
    )
    recovery_region = node_payload_view(run.projection, planner)["task_region_id"]
    assert task_states_view(run.projection)[recovery_region] == "accepted"
    assert task_states_view(build_projection(run.events))[recovery_region] == "accepted"
    assert not any(
        blocker.get("task_region_id") == recovery_region
        for blocker in project_final_invariant_blockers(run.events, projection=run.projection)
    )
