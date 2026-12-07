"""Final-audit leases require a resolvable evidence contract."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from orchestrator.graph import (
    authoritative_batch_verification_report_ids,
    check_results_view,
    compile_routine,
    FakeClock,
    final_audit_check_authority,
    final_audit_check_candidate_id,
    GraphCommandContext,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    input_bindings_for_node_view,
    last_deferred_reasons_view,
    node_payload_view,
    node_states_view,
    output_record_payloads_view,
    reduce_event,
    resolve_verification_decision_context,
)
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    _check_record,
    _verification_record,
    member_delivery_payload,
    rejections,
    unit_routine,
)
from tests.unit.test_graph_final_audit_recovery import (
    _add_check_audit,
    _closed_unit_with_failed_audit,
    _two_closed_units_with_checks,
)
from tests.unit.test_graph_candidate_identity_collisions import _apply_patch, _edge
from tests.unit.test_verification_evidence_context import _audit_events

pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize("port", ["check_result", "check_result_probe"])
def test_final_audit_alias_without_canonical_recovery_check_is_not_leased(port: str) -> None:
    run, original_audit, _ = _closed_unit_with_failed_audit()
    check_id = input_bindings_for_node_view(run.projection, original_audit)[
        "dynamic_feature_acceptance"
    ].record_ids[0]
    _add_check_audit(run, "unrecoverable-audit", [(port, check_id)])

    grants = run.tick(base_snapshot_id="baseline")
    assert "unrecoverable-audit" not in grants
    assert any(node.startswith("planner-recover-") for node in grants)
    assert "unrecoverable-audit" not in run.leases
    assert last_deferred_reasons_view(run.projection)["unrecoverable-audit"] == (
        "final_audit_requires_canonical_acceptance_check"
    )


def test_final_audit_without_check_does_not_block_an_unrelated_worker() -> None:
    run = UnitRun(unit_routine(steps=1), task_units=False).start()
    _add_check_audit(run, "no-check-audit", [])

    grants = run.tick(base_snapshot_id="baseline")
    assert "no-check-audit" not in grants
    assert "worker-s-01-t-01" in grants
    assert last_deferred_reasons_view(run.projection)["no-check-audit"] == (
        "final_audit_requires_canonical_acceptance_check"
    )


@pytest.mark.parametrize("historically_ready", [False, True])
def test_unsupported_audit_does_not_block_recovery_of_a_failed_audit(
    historically_ready: bool,
) -> None:
    def add_unsupported_audit(run: UnitRun, audit: str) -> None:
        check_id = input_bindings_for_node_view(run.projection, audit)[
            "dynamic_feature_acceptance"
        ].record_ids[0]
        _add_check_audit(run, "unsupported-audit", [("check_result_probe", check_id)])
        if historically_ready:
            # Replay a ready state left by a prior scheduler before admission
            # checks were introduced; the next accepted tick must repair it.
            ready = graph_event(
                "node_state_changed",
                {"node_id": "unsupported-audit", "new_state": "ready"},
                position=len(run.events),
            ).model_copy(update={"run_id": run.run_id})
            run.projection = reduce_event(run.projection, ready, enforce_relationships=True)
            run.events.append(ready)
        else:
            # An active lease forces the real driver to issue a zero-grant tick.
            run.command("schedule_tick", {"max_grants": 0, "base_snapshot_id": "baseline"})

    run, _, failure_id = _closed_unit_with_failed_audit(before_submit=add_unsupported_audit)
    grants = run.tick(base_snapshot_id="baseline")
    assert "unsupported-audit" not in grants
    assert node_states_view(run.projection)["unsupported-audit"] != "ready"
    recovery = [
        node_id
        for node_id in run.states()
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == failure_id
    ]
    assert len(recovery) == 1
    if recovery[0] not in grants:
        assert recovery[0] in run.tick(base_snapshot_id="baseline")
    assert recovery[0] in run.leases


def test_ready_audit_with_later_unbound_required_edge_does_not_block_recovery() -> None:
    def change_ready_audit(run: UnitRun, audit: str) -> None:
        check_id = input_bindings_for_node_view(run.projection, audit)[
            "dynamic_feature_acceptance"
        ].record_ids[0]
        check = output_record_payloads_view(run.projection)[check_id]
        ready_audit = {
            "node_id": "changed-ready-audit",
            "kind": "verifier",
            "role": "verifier",
            "semantic_stage": "final_audit",
            "state": "planned",
            "inputs": [
                {
                    "port": "dynamic_feature_acceptance",
                    "direction": "input",
                    "schema": "CheckResult",
                    "required": True,
                },
                {
                    "port": "check_result_missing",
                    "direction": "input",
                    "schema": "CheckResult",
                    "required": False,
                },
            ],
        }
        acceptance = _edge(
            "changed-acceptance",
            check.producer_node_id,
            check.port,
            "changed-ready-audit",
            "dynamic_feature_acceptance",
            {"record_id": check_id, "record_type": "check_result", "schema": "CheckResult"},
        )
        _apply_patch(
            run,
            [{"op": "create_node", "node": ready_audit}, acceptance],
            proposer="planner-test",
            patch_id="create-changing-audit",
        )
        run.command("schedule_tick", {"max_grants": 0, "base_snapshot_id": "baseline"})
        assert node_states_view(run.projection)["changed-ready-audit"] == "ready"

        required_edge = _edge(
            "changed-required-edge",
            check.producer_node_id,
            check.port,
            "changed-ready-audit",
            "check_result_missing",
            {
                "record_id": "not-produced-check",
                "record_type": "check_result",
                "schema": "CheckResult",
            },
        )
        _apply_patch(run, [required_edge], proposer="planner-test", patch_id="add-required-input")
        assert "check_result_missing" not in input_bindings_for_node_view(
            run.projection, "changed-ready-audit"
        )

    run, _, failure_id = _closed_unit_with_failed_audit(before_submit=change_ready_audit)
    grants = run.tick(base_snapshot_id="baseline")
    assert "changed-ready-audit" not in grants
    assert node_states_view(run.projection)["changed-ready-audit"] == "blocked"
    recovery = [
        node_id
        for node_id in run.states()
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == failure_id
    ]
    assert len(recovery) == 1
    if recovery[0] not in grants:
        assert recovery[0] in run.tick(base_snapshot_id="baseline")


def test_blocked_audit_becomes_ready_and_leases_after_required_evidence_arrives() -> None:
    run, audit, _ = _closed_unit_with_failed_audit()
    check_id = input_bindings_for_node_view(run.projection, audit)[
        "dynamic_feature_acceptance"
    ].record_ids[0]
    check = output_record_payloads_view(run.projection)[check_id]
    _add_check_audit(run, "repairable-audit", [("dynamic_feature_acceptance", None)])
    ready = graph_event(
        "node_state_changed",
        {"node_id": "repairable-audit", "new_state": "ready"},
        position=len(run.events),
    ).model_copy(update={"run_id": run.run_id})
    run.projection = reduce_event(run.projection, ready, enforce_relationships=True)
    run.events.append(ready)

    run.command("schedule_tick", {"max_grants": 0, "base_snapshot_id": "baseline"})
    assert node_states_view(run.projection)["repairable-audit"] == "blocked"
    _apply_patch(
        run,
        [
            _edge(
                "repairable-check",
                check.producer_node_id,
                check.port,
                "repairable-audit",
                "dynamic_feature_acceptance",
                {"record_id": check_id, "record_type": "check_result", "schema": "CheckResult"},
            )
        ],
        proposer="planner-test",
        patch_id="repair-audit-evidence",
    )
    result = run.command("schedule_tick", {"max_grants": 0, "base_snapshot_id": "baseline"})
    assert not any(event.event_type == "lease_granted" for event in result.events)
    assert node_states_view(run.projection)["repairable-audit"] == "ready"
    assert "repairable-audit" in run.tick(base_snapshot_id="baseline")
    assert run.leases["repairable-audit"]["base_snapshot_id"] == (
        check.value.execution_snapshot_id or check.value.base_snapshot_id
    )
    assert (
        node_states_view(build_projection(run.events))["repairable-audit"]
        == node_states_view(run.projection)["repairable-audit"]
    )


@pytest.mark.parametrize("has_runnable_work", [False, True])
@pytest.mark.parametrize("linked_to_failed_check", [False, True])
def test_unsupported_audit_does_not_block_failed_check_recovery(
    has_runnable_work: bool, linked_to_failed_check: bool
) -> None:
    run = UnitRun(unit_routine(steps=1, checks=()), task_units=False).start()
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    assert worker in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(worker))
    assert verifier in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(verifier, verdict="pass"))
    report = next(
        record
        for record in output_record_payloads_view(run.projection).values()
        if record.record_type == "verification_report" and record.producer_node_id == verifier
    )
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": "unrelated-failing-check",
                    "kind": "check",
                    "role": "invariant_gate",
                    "state": "planned",
                    "task_region_id": "unrelated-check-region",
                    "command_definition": {"argv": ["false"]},
                },
            },
            _edge(
                "failing-check-context",
                verifier,
                "verification_report",
                "unrelated-failing-check",
                "verification_evidence",
                {
                    "record_id": report.record_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            ),
        ],
        proposer="planner-test",
        patch_id="failing-check",
    )
    if linked_to_failed_check:
        _apply_patch(
            run,
            [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "unsupported-check-audit",
                        "kind": "verifier",
                        "role": "verifier",
                        "semantic_stage": "final_audit",
                        "state": "planned",
                        "inputs": [
                            {
                                "port": "candidate_under_test",
                                "direction": "input",
                                "schema": "ImplementationCandidate",
                                "required": True,
                            },
                            {
                                "port": "check_result_probe",
                                "direction": "input",
                                "schema": "CheckResult",
                                "required": True,
                            },
                        ],
                    },
                },
                _edge(
                    "unsupported-candidate",
                    worker,
                    "candidate",
                    "unsupported-check-audit",
                    "candidate_under_test",
                    {
                        "record_id": report.candidate_id,
                        "record_type": "candidate",
                        "schema": "ImplementationCandidate",
                    },
                ),
                _edge(
                    "unsupported-failed-check",
                    "unrelated-failing-check",
                    "check_result",
                    "unsupported-check-audit",
                    "check_result_probe",
                    {
                        "record_type": "check_result",
                        "schema": "CheckResult",
                        "status": "failed",
                    },
                ),
            ],
            proposer="planner-test",
            patch_id="unsupported-check-audit",
        )
    else:
        _add_check_audit(run, "unsupported-check-audit", [])
    assert "unrelated-failing-check" in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop("unrelated-failing-check")
    if has_runnable_work:
        _apply_patch(
            run,
            [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "runnable-worker",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "objective": "Do the independent runnable work",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["The independent work is complete"],
                        "task_region_id": "runnable-region",
                        "candidate_id": "runnable-candidate",
                    },
                }
            ],
            proposer="planner-test",
            patch_id="runnable-work",
        )
        run.command("schedule_tick", {"max_grants": 0, "base_snapshot_id": "baseline"})
        assert node_states_view(run.projection)["runnable-worker"] == "ready"
    record = _check_record(
        "unrelated-failing-check", "unrelated-check-region", report.candidate_id, 1, lease, "fail"
    )
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload("unrelated-failing-check", lease, len(run.events) - 1, [record]),
        )
    )
    if has_runnable_work:
        assert not any(
            (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
            == record["record_id"]
            for node_id in run.states()
        )
        assert "runnable-worker" in run.tick(base_snapshot_id="baseline")
        assert not rejections(run.deliver("runnable-worker"))
    for _ in range(2):
        run.tick(base_snapshot_id="baseline")
    recovery = [
        node_id
        for node_id in run.states()
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == record["record_id"]
    ]
    assert len(recovery) == 1
    assert recovery[0] in run.leases


def test_canonical_audit_with_unbound_required_edge_does_not_own_failed_check() -> None:
    run = UnitRun(unit_routine(steps=1, checks=("lint",)), task_units=False).start()
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    batch_check = "check-s-01-t-01-auto_verify-lint"
    assert worker in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(worker))
    assert {verifier, batch_check} <= set(run.tick(base_snapshot_id="baseline"))
    assert not rejections(run.deliver(batch_check, verdict="pass"))
    assert not rejections(run.deliver(verifier, verdict="pass"))
    records = output_record_payloads_view(run.projection)
    passing = next(
        record
        for record in records.values()
        if record.record_type == "check_result" and record.producer_node_id == batch_check
    )
    report = next(
        record
        for record in records.values()
        if record.record_type == "verification_report" and record.producer_node_id == verifier
    )
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": "failing-check-with-audit-owner",
                    "kind": "check",
                    "role": "invariant_gate",
                    "state": "planned",
                    "task_region_id": "failed-owner-region",
                    "command_definition": {"argv": ["false"]},
                },
            },
            {
                "op": "create_node",
                "node": {
                    "node_id": "ineligible-owner-audit",
                    "kind": "verifier",
                    "role": "verifier",
                    "semantic_stage": "final_audit",
                    "state": "planned",
                    "inputs": [
                        {
                            "port": "candidate_under_test",
                            "direction": "input",
                            "schema": "ImplementationCandidate",
                            "required": True,
                        },
                        {
                            "port": "dynamic_feature_acceptance",
                            "direction": "input",
                            "schema": "CheckResult",
                            "required": True,
                        },
                        {
                            "port": "check_result_owner",
                            "direction": "input",
                            "schema": "CheckResult",
                            "required": True,
                        },
                        {
                            "port": "check_result_missing",
                            "direction": "input",
                            "schema": "CheckResult",
                            "required": True,
                        },
                    ],
                },
            },
            _edge(
                "check-owner-context",
                verifier,
                "verification_report",
                "failing-check-with-audit-owner",
                "verification_evidence",
                {
                    "record_id": report.record_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            ),
            _edge(
                "owner-candidate",
                worker,
                "candidate",
                "ineligible-owner-audit",
                "candidate_under_test",
                {
                    "record_id": passing.candidate_id,
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            ),
            _edge(
                "owner-acceptance",
                passing.producer_node_id,
                passing.port,
                "ineligible-owner-audit",
                "dynamic_feature_acceptance",
                {
                    "record_id": passing.record_id,
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            ),
            _edge(
                "owner-failed-check",
                "failing-check-with-audit-owner",
                "check_result",
                "ineligible-owner-audit",
                "check_result_owner",
                {"record_type": "check_result", "schema": "CheckResult", "status": "failed"},
            ),
            _edge(
                "owner-missing-check",
                passing.producer_node_id,
                passing.port,
                "ineligible-owner-audit",
                "check_result_missing",
                {
                    "record_id": "not-produced-check",
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            ),
        ],
        proposer="planner-test",
        patch_id="check-with-ineligible-audit",
    )
    assert "failing-check-with-audit-owner" in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop("failing-check-with-audit-owner")
    record = _check_record(
        "failing-check-with-audit-owner",
        "failed-owner-region",
        report.candidate_id,
        1,
        lease,
        "fail",
    )
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(
                "failing-check-with-audit-owner", lease, len(run.events) - 1, [record]
            ),
        )
    )
    bindings = input_bindings_for_node_view(run.projection, "ineligible-owner-audit")
    assert bindings["check_result_owner"].record_ids == [record["record_id"]]
    assert "check_result_missing" not in bindings
    for _ in range(2):
        run.tick(base_snapshot_id="baseline")
    recovery = [
        node_id
        for node_id in run.states()
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == record["record_id"]
    ]
    assert len(recovery) == 1
    assert recovery[0] in run.leases


def test_final_audit_rejects_a_pass_superseded_by_same_checks_later_failure() -> None:
    run = UnitRun(unit_routine(steps=2, checks=("lint",)))
    compiled = compile_routine(
        run.routine, run.clock, run.ids, run_id=run.run_id, task_units=run.task_units
    )
    members = {
        node_id: f"batch-{index}"
        for index in (1, 2)
        for node_id in (
            f"worker-s-{index:02d}-t-{index:02d}",
            f"verifier-s-{index:02d}-t-{index:02d}",
            f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint",
        )
    }
    # Give the compiled task members actual batch provenance before seeding;
    # their reports must also consume their check results before acceptance.
    batch_events = []
    for event in compiled:
        batch_id = (
            members.get(event.payload.get("node_id"))
            if event.event_type == "node_created"
            else None
        )
        if batch_id is not None:
            payload = {
                **event.payload,
                "semantic_stage": "effectful_batch",
                "declared_batch_id": batch_id,
            }
            if str(payload["node_id"]).startswith("verifier-"):
                payload["inputs"] = [
                    *payload["inputs"],
                    {
                        "port": "check_result_1",
                        "direction": "input",
                        "schema": "CheckResult",
                        "required": True,
                    },
                ]
            event = event.model_copy(update={"payload": payload})
        batch_events.append(event)
    assert not rejections(run.command("seed_compiled_events", {"events": batch_events}))
    assert not rejections(run.command("accept_run", {}))
    assert not rejections(run.command("start", {}))
    _apply_patch(
        run,
        [
            _edge(
                f"batch-{index}-check-to-verifier",
                f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint",
                "check_result",
                f"verifier-s-{index:02d}-t-{index:02d}",
                "check_result_1",
                {"record_type": "check_result", "schema": "CheckResult", "status": "passed"},
            )
            for index in (1, 2)
        ],
        proposer="planner-test",
        patch_id="batch-verification-checks",
    )
    for index in (1, 2):
        worker = f"worker-s-{index:02d}-t-{index:02d}"
        check = f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint"
        verifier = f"verifier-s-{index:02d}-t-{index:02d}"
        assert worker in run.tick(base_snapshot_id="baseline")
        assert not rejections(run.deliver(worker))
        assert check in run.tick(base_snapshot_id="baseline")
        assert not rejections(run.deliver(check, verdict="pass"))
        assert verifier in run.tick(base_snapshot_id="baseline")
        assert not rejections(run.deliver(verifier, verdict="pass"))
        assert run.unit_for(worker).unit.status == "closed"

    records = output_record_payloads_view(run.projection)
    authoritative, ambiguous = authoritative_batch_verification_report_ids(
        run.projection, {"batch-1", "batch-2"}
    )
    assert not ambiguous
    assert set(authoritative) == {"batch-1", "batch-2"}
    previous = next(
        record
        for record in records.values()
        if record.record_type == "check_result"
        and record.producer_node_id == "check-s-02-t-02-auto_verify-lint"
    )
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": "repeated-final-check",
                    "kind": "check",
                    "role": "acceptance_gate",
                    "semantic_stage": "final_acceptance",
                    "state": "planned",
                    "declared_batch_ids": ["batch-1", "batch-2"],
                    "base_snapshot_selection": "latest_accepted",
                    "command_definition": {"argv": ["true"]},
                    "inputs": [
                        {
                            "port": f"verification_report_batch_{index}",
                            "direction": "input",
                            "schema": "VerificationReport",
                            "required": True,
                        }
                        for index in (1, 2)
                    ],
                },
            },
            *[
                _edge(
                    f"repeated-final-check-report-{index}",
                    f"verifier-s-{index:02d}-t-{index:02d}",
                    "verification_report",
                    "repeated-final-check",
                    f"verification_report_batch_{index}",
                    {
                        "record_id": authoritative[f"batch-{index}"],
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "passed",
                    },
                )
                for index in (1, 2)
            ],
        ],
        proposer="planner-test",
        patch_id="repeated-final-check",
    )
    assert "repeated-final-check" in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop("repeated-final-check")
    assert previous.task_region_id is not None and previous.candidate_id is not None
    passed = _check_record(
        "repeated-final-check", previous.task_region_id, previous.candidate_id, 1, lease, "pass"
    )
    passed["record_id"] = "repeated-check-passed"
    failed = deepcopy(passed)
    failed["record_id"] = "repeated-check-failed"
    failed["value"].update(status="failed", classification="failed", exit_code=1)
    result = run.command(
        "submit_callback",
        _callback_payload("repeated-final-check", lease, len(run.events) - 1, [passed, failed]),
    )
    assert not rejections(result)
    failed_event = next(
        event
        for event in result.events
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_id") == "repeated-check-failed"
    )
    before_failure = build_projection(
        [event for event in run.events if event.position < failed_event.position]
    )
    assert final_audit_check_authority(before_failure, "repeated-check-passed") == (
        lease["base_snapshot_id"],
        previous.candidate_id,
    )
    assert check_results_view(run.projection)["repeated-final-check"].record_id == (
        "repeated-check-failed"
    )
    assert final_audit_check_authority(run.projection, "repeated-check-passed") is None
    _add_check_audit(
        run, "audit-with-stale-check", [("dynamic_feature_acceptance", "repeated-check-passed")]
    )
    assert input_bindings_for_node_view(run.projection, "audit-with-stale-check")[
        "dynamic_feature_acceptance"
    ].record_ids == ["repeated-check-passed"]
    assert "audit-with-stale-check" not in run.tick(base_snapshot_id="baseline")
    assert "audit-with-stale-check" not in run.leases
    assert last_deferred_reasons_view(run.projection)["audit-with-stale-check"] == (
        "missing_or_inconsistent_final_audit_snapshot_evidence"
    )


def test_accepted_final_check_resolves_record_id_despite_logical_id_collision() -> None:
    run = UnitRun(unit_routine(steps=2, checks=("lint",)), task_units=False).start()
    first_worker, second_worker = "worker-s-01-t-01", "worker-s-02-t-02"
    second_candidate_id = (node_payload_view(run.projection, second_worker) or {})["candidate_id"]
    for index, worker in enumerate((first_worker, second_worker), start=1):
        verifier = f"verifier-s-{index:02d}-t-{index:02d}"
        check = f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint"
        assert worker in run.tick(base_snapshot_id="baseline")
        lease = run.leases.pop(worker)
        payload = member_delivery_payload(
            run.projection,
            worker,
            lease,
            verdict="pass",
            sequence=index,
            observed_graph_position=len(run.events) - 1,
        )
        # The first accepted record ID collides with the second logical ID.
        payload["payload"]["output_records"][0]["record_id"] = (
            second_candidate_id if index == 1 else "second-exact-record"
        )
        assert not rejections(run.command("submit_callback", payload))
        assert {verifier, check} <= set(run.tick(base_snapshot_id="baseline"))
        assert not rejections(run.deliver(check, verdict="pass"))
        if index == 1:
            assert not rejections(run.deliver(verifier, verdict="pass"))
        else:
            verifier_lease = run.leases.pop(verifier)
            region = (node_payload_view(run.projection, worker) or {})["task_region_id"]
            report = _verification_record(verifier, region, "second-exact-record", "REQ-1", "pass")
            assert not rejections(
                run.command(
                    "submit_callback",
                    _callback_payload(verifier, verifier_lease, len(run.events) - 1, [report]),
                )
            )

    records = output_record_payloads_view(run.projection)
    check_record = next(
        record
        for record in records.values()
        if record.record_type == "check_result" and record.producer_node_id == check
    )
    assert check_record.candidate_id == second_candidate_id
    assert "second-exact-record" in check_record.candidate_record_ids
    _add_check_audit(
        run, "logical-id-audit", [("dynamic_feature_acceptance", check_record.record_id)]
    )
    bindings = input_bindings_for_node_view(run.projection, "logical-id-audit")
    assert bindings["dynamic_feature_acceptance"].record_ids == [check_record.record_id]
    assert final_audit_check_candidate_id(check_record, records.get) == "second-exact-record"
    ambiguous = check_record.model_copy(
        update={
            "candidate_record_id": None,
            "candidate_record_ids": ["second-exact-record", second_candidate_id],
            "value": check_record.value.model_copy(
                update={"candidate_record_ids": ["second-exact-record", second_candidate_id]}
            ),
        }
    )
    conflicting = check_record.model_copy(
        update={
            "candidate_record_id": "second-exact-record",
            "candidate_record_ids": [second_candidate_id],
            "value": check_record.value.model_copy(
                update={"candidate_record_ids": [second_candidate_id]}
            ),
        }
    )
    mismatched_nested = check_record.model_copy(
        update={
            "value": check_record.value.model_copy(
                update={"candidate_record_ids": [second_candidate_id]}
            )
        }
    )
    for invalid in (ambiguous, conflicting, mismatched_nested):
        assert final_audit_check_candidate_id(invalid, records.get) is None


@pytest.mark.parametrize("check_index", [0, 1], ids=["stale", "current"])
def test_final_audit_optional_bound_acceptance_check_is_not_leased(check_index: int) -> None:
    run, checks = _two_closed_units_with_checks()
    _add_check_audit(
        run,
        "optional-audit",
        [("dynamic_feature_acceptance", checks[check_index])],
        required=False,
    )
    assert input_bindings_for_node_view(run.projection, "optional-audit")[
        "dynamic_feature_acceptance"
    ].record_ids == [checks[check_index]]

    assert "optional-audit" not in run.tick(base_snapshot_id="baseline")
    assert "optional-audit" not in run.leases
    assert last_deferred_reasons_view(run.projection)["optional-audit"] == (
        "final_audit_requires_required_acceptance_check"
    )


@pytest.mark.parametrize("historical_bound", [False, True])
def test_canonical_audit_allows_optional_historical_check(historical_bound: bool) -> None:
    run, checks = _two_closed_units_with_checks()
    records = output_record_payloads_view(run.projection)
    historical = records[checks[0]]
    current = records[checks[1]]
    node = {
        "node_id": "audit-with-optional-history",
        "kind": "verifier",
        "role": "verifier",
        "semantic_stage": "final_audit",
        "state": "planned",
        "inputs": [
            {
                "port": "dynamic_feature_acceptance",
                "direction": "input",
                "schema": "CheckResult",
                "required": True,
            },
            {
                "port": "check_result_previous",
                "direction": "input",
                "schema": "CheckResult",
                "required": False,
            },
        ],
    }
    acceptance = _edge(
        "current-acceptance",
        current.producer_node_id,
        current.port,
        "audit-with-optional-history",
        "dynamic_feature_acceptance",
        {"record_id": checks[1], "record_type": "check_result", "schema": "CheckResult"},
    )
    edge = _edge(
        "optional-history",
        historical.producer_node_id,
        historical.port,
        "audit-with-optional-history",
        "check_result_previous",
        {
            "record_id": checks[0] if historical_bound else "absent-history",
            "record_type": "check_result",
            "schema": "CheckResult",
        },
    )
    edge["required"] = False
    _apply_patch(
        run,
        [{"op": "create_node", "node": node}, acceptance, edge],
        proposer="planner-test",
        patch_id="optional-history",
    )
    bindings = input_bindings_for_node_view(run.projection, "audit-with-optional-history")
    assert ("check_result_previous" in bindings) is historical_bound
    assert "audit-with-optional-history" in run.tick(base_snapshot_id="baseline")
    assert run.leases["audit-with-optional-history"]["base_snapshot_id"] == (
        records[checks[1]].value.execution_snapshot_id or records[checks[1]].value.base_snapshot_id
    )


@pytest.mark.parametrize(
    "has_obligations,declare_check,should_lease",
    [(False, True, False), (True, True, True), (True, False, False)],
    ids=["missing-obligations", "valid", "undeclared-check"],
)
@pytest.mark.parametrize("historical_bound", [False, True])
def test_final_audit_decision_preflight_does_not_block_unrelated_work(
    has_obligations: bool, declare_check: bool, should_lease: bool, historical_bound: bool
) -> None:
    events = []
    for item in _audit_events():
        payload = deepcopy(item.payload)
        if payload.get("record_id") == "check-final-record":
            payload["evaluated_record_ids"] = ["candidate-core-record", "file-state-core-record"]
        if item.event_type == "node_created" and payload.get("node_id") == "planner-plan":
            if not has_obligations:
                payload["acceptance"] = []
                payload["rubric"] = []
            if not declare_check:
                payload["inputs"] = [
                    declaration
                    for declaration in payload["inputs"]
                    if declaration["port"] != "dynamic_feature_acceptance"
                ]
            payload["inputs"].append(
                {
                    "port": "check_result_previous",
                    "direction": "input",
                    "schema": "CheckResult",
                    "required": False,
                }
            )
        events.append(item.model_copy(update={"payload": payload}))

    def append(kind: str, payload: dict) -> None:
        events.append(graph_event(kind, payload, position=len(events) + 1))

    append(
        "verification_passed",
        {
            "node_id": "batch-verifier",
            "verifier_node_id": "batch-verifier",
            "candidate_id": "candidate-core-record",
            "task_region_id": "batch-core",
            "record_id": "batch-report",
            "outcome": "passed",
            "evidence": [],
            "value": {"outcome": "passed", "grades": []},
        },
    )
    append(
        "edge_created",
        {
            "edge_id": "optional-history",
            "from_node_id": "check-core-1",
            "from_port": "check_result",
            "to_node_id": "planner-plan",
            "to_port": "check_result_previous",
            "required": False,
        },
    )
    if historical_bound:
        record = next(
            item for item in events if item.payload.get("record_id") == "check-core-record-1"
        )
        append(
            "input_bound",
            {
                "edge_id": "optional-history",
                "to_node_id": "planner-plan",
                "to_port": "check_result_previous",
                "record_ids": ["check-core-record-1"],
                "record_bound_positions": {"check-core-record-1": record.position},
                "bound_at_position": len(events) + 1,
            },
        )
    projection = build_projection(events)
    if has_obligations:
        context = resolve_verification_decision_context(projection, "planner-plan")
        assert context.candidate_record_ids == ("candidate-core-record",)
        if not declare_check:
            assert context.mandatory_check_receipts == ()
    else:
        # The Pydantic wrapper is a separate exception from the domain error.
        with pytest.raises(ValidationError, match="verification request has no obligations"):
            resolve_verification_decision_context(projection, "planner-plan")

    node = node_payload_view(projection, "planner-plan") or {}
    append(
        "node_created",
        {
            "node_id": "unrelated-check",
            "kind": "check",
            "role": "acceptance_gate",
            "state": "planned",
            "cache_authority_hash": node["cache_authority_hash"],
            "command_definition": {"argv": ["true"]},
        },
    )
    append("run_lifecycle_changed", {"to_state": "active"})
    projection = build_projection(events)
    emitted = apply_command(
        projection,
        events,
        "schedule_tick",
        {"max_grants": 20, "base_snapshot_id": "candidate-snapshot"},
        GraphCommandContext(run_id="decision-run", current_graph_position=len(events)),
        FakeClock(),
        SequentialIdGenerator(),
    )
    grants = {
        event.payload.get("node_id") for event in emitted if event.event_type == "lease_granted"
    }
    assert "unrelated-check" in grants
    assert ("planner-plan" in grants) is should_lease
    if not should_lease:
        assert any(
            event.event_type == "node_deferred"
            and event.payload.get("node_id") == "planner-plan"
            and event.payload.get("reason")
            == (
                "invalid_final_audit_decision_evidence"
                if not has_obligations
                else "final_audit_requires_required_acceptance_check"
            )
            for event in emitted
        )
