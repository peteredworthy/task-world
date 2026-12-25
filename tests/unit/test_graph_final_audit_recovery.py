"""Run-wide audits remain obligations after their source task has closed."""

from collections.abc import Callable
from functools import cache

import pytest

from orchestrator.graph import (
    build_projection,
    input_bindings_for_node_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
    project_final_invariant_blockers,
    resolve_node_base_snapshot,
    run_state,
    ScheduleTickCommand,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    _check_record,
    _verification_record,
    _worker_records,
    rejections,
    started_run,
)
from tests.unit.test_graph_candidate_identity_collisions import _apply_patch, _edge

pytestmark = pytest.mark.graph_qualification

AUDIT = "audit-final"
CANDIDATE_RECORD_ID = "candidate-record-distinct"


def _selected_audit_snapshot(run: UnitRun, node_id: str) -> str | None:
    """Inspect snapshot policy even when audit admission defers the node."""
    return resolve_node_base_snapshot(
        run.projection, ScheduleTickCommand(base_snapshot_id="baseline"), node_id
    )[0]


@cache
def _closed_unit_with_leased_audit(explicit_snapshot: bool) -> UnitRun:
    run = started_run(steps=1, checks=("lint",))
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check = next(node for node in run.states() if node.startswith("check-"))
    unit = run.unit_for(worker)
    candidate_record_id = CANDIDATE_RECORD_ID

    assert worker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(worker)
    records = _worker_records(
        worker, unit.unit_id, 1, lease, len(run.events), unit.unit.current_candidate_id, None
    )
    records[0]["record_id"] = candidate_record_id
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(worker, lease, len(run.events) - 1, records)
        )
    )

    assert {verifier, check} <= set(run.tick(base_snapshot_id="baseline"))
    verifier_lease = run.leases.pop(verifier)
    passed = _verification_record(verifier, unit.unit_id, candidate_record_id, "REQ-1", "pass")
    assert not rejections(
        run.command(
            "submit_callback",
            _callback_payload(verifier, verifier_lease, len(run.events) - 1, [passed]),
        )
    )
    check_lease = run.leases.pop(check)
    checked = _check_record(check, unit.unit_id, candidate_record_id, 1, check_lease, "pass")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(check, check_lease, len(run.events) - 1, [checked])
        )
    )
    assert run.unit_for(worker).unit.status == "closed"

    audit = AUDIT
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
                    **({"base_snapshot_selection": "latest_accepted"} if explicit_snapshot else {}),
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
                verifier,
                "verification_report",
                audit,
                "verification_report_batch_1",
                {
                    "record_id": passed["record_id"],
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
                {
                    "record_type": "requirement_record",
                    "schema": "RequirementRecord",
                },
            ),
            _edge(
                "audit-check",
                check,
                "check_result",
                audit,
                "dynamic_feature_acceptance",
                {
                    "record_id": checked["record_id"],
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
    return run


def _closed_unit_with_failed_audit(
    *,
    explicit_snapshot: bool = True,
    before_submit: Callable[[UnitRun, str], None] | None = None,
) -> tuple[UnitRun, str, str]:
    run, audit, failure_id = _failed_audit(explicit_snapshot, before_submit)
    return run.fork(), audit, failure_id


@cache
def _failed_audit(
    explicit_snapshot: bool, before_submit: Callable[[UnitRun, str], None] | None
) -> tuple[UnitRun, str, str]:
    run = _closed_unit_with_leased_audit(explicit_snapshot).fork()
    lease = run.leases.pop(AUDIT)
    if before_submit is not None:
        before_submit(run, AUDIT)
    failed = _verification_record(AUDIT, "audit-region", CANDIDATE_RECORD_ID, "REQ-1", "fail")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(AUDIT, lease, len(run.events) - 1, [failed])
        )
    )
    return run, AUDIT, str(failed["record_id"])


def test_final_audit_without_explicit_selection_uses_its_accepted_check_snapshot() -> None:
    run, audit, failure_id = _closed_unit_with_failed_audit(explicit_snapshot=False)
    records = output_record_payloads_view(run.projection)
    failure = records[failure_id]
    check = next(
        records[record_id]
        for record_id in failure.evaluated_record_ids
        if record_id in records and records[record_id].record_type == "check_result"
    )
    lease = next(item for item in leases_view(run.projection).values() if item.node_id == audit)
    assert lease.base_snapshot_id == (
        check.value.execution_snapshot_id or check.value.base_snapshot_id
    )


def test_failed_run_wide_audit_blocks_completion_and_schedules_its_recovery() -> None:
    run, audit, failure_id = _closed_unit_with_failed_audit()

    blockers = project_final_invariant_blockers(run.events, projection=run.projection)
    assert any(
        item.get("kind") == "failed_final_audit"
        and item.get("node_id") == audit
        and failure_id in item.get("support_ids", [])
        for item in blockers
    )
    result = run.command("complete", {})
    assert rejections(result)
    assert run_state(run.projection) == "active"

    run.tick(base_snapshot_id="baseline")
    recovery = next(
        node_id
        for node_id in run.states()
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == failure_id
    )
    assert (node_payload_view(run.projection, recovery) or {}).get("recovery_of_node_id") == audit
    assert input_bindings_for_node_view(run.projection, recovery)[
        "verification_evidence"
    ].record_ids == [failure_id]


def test_passing_another_audit_of_the_same_failed_candidate_does_not_clear_failure() -> None:
    run, audit, failure_id = _closed_unit_with_failed_audit()
    records = output_record_payloads_view(run.projection)
    failed = records[failure_id]
    original_bindings = input_bindings_for_node_view(run.projection, audit)
    replacement = "stale-audit"
    node = node_payload_view(run.projection, audit)
    assert node is not None
    _apply_patch(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": replacement,
                    "kind": "verifier",
                    "role": "verifier",
                    "semantic_stage": "final_audit",
                    "state": "planned",
                    "base_snapshot_selection": "latest_accepted",
                    "inputs": node["inputs"],
                },
            },
            *[
                _edge(
                    f"stale-{port}",
                    records[binding.record_ids[0]].producer_node_id,
                    records[binding.record_ids[0]].port,
                    replacement,
                    port,
                    {
                        "record_id": binding.record_ids[0],
                        "record_type": records[binding.record_ids[0]].record_type,
                        "schema": records[binding.record_ids[0]].schema_,
                    },
                )
                for port, binding in original_bindings.items()
            ],
        ],
        proposer="planner-test",
        patch_id="stale-reaudit",
    )
    assert replacement in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(replacement)
    passed = _verification_record(replacement, "audit-region", failed.candidate_id, "REQ-1", "pass")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(replacement, lease, len(run.events) - 1, [passed])
        )
    )
    assert any(
        item.get("kind") == "failed_final_audit" and failure_id in item.get("support_ids", [])
        for item in project_final_invariant_blockers(run.events, projection=run.projection)
    )
    assert rejections(run.command("complete", {}))


@pytest.mark.parametrize("evidence", ["missing", "contradictory"])
def test_final_audit_is_not_leased_without_matching_check_snapshot(evidence: str) -> None:
    run, audit, _ = _closed_unit_with_failed_audit()
    records = output_record_payloads_view(run.projection)
    original_bindings = input_bindings_for_node_view(run.projection, audit)
    node = node_payload_view(run.projection, audit)
    assert node is not None
    replacement = f"audit-{evidence}"
    replacement_node = {
        "node_id": replacement,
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
            }
        ],
    }
    edges: list[dict] = []
    if evidence == "contradictory":
        replacement_node.update(base_snapshot_selection="run_baseline", inputs=node["inputs"])
        edges = [
            _edge(
                f"{evidence}-{port}",
                records[binding.record_ids[0]].producer_node_id,
                records[binding.record_ids[0]].port,
                replacement,
                port,
                {
                    "record_id": binding.record_ids[0],
                    "record_type": records[binding.record_ids[0]].record_type,
                    "schema": records[binding.record_ids[0]].schema_,
                },
            )
            for port, binding in original_bindings.items()
        ]
    _apply_patch(
        run,
        [{"op": "create_node", "node": replacement_node}, *edges],
        proposer="planner-test",
        patch_id=f"audit-{evidence}",
    )
    assert replacement not in run.tick(base_snapshot_id="baseline")
    assert replacement not in run.leases


def _add_check_audit(
    run: UnitRun,
    node_id: str,
    checks: list[tuple[str, str | None]],
    *,
    selection: str | None = None,
    selection_region: str | None = None,
    required: bool = True,
) -> None:
    records = output_record_payloads_view(run.projection)
    node = {
        "node_id": node_id,
        "kind": "verifier",
        "role": "verifier",
        "semantic_stage": "final_audit",
        "state": "planned",
        "inputs": [
            {"port": port, "direction": "input", "schema": "CheckResult", "required": required}
            for port, _ in checks
        ],
    }
    if selection is not None:
        node["base_snapshot_selection"] = selection
    if selection_region is not None:
        node["base_snapshot_region_id"] = selection_region
    edges = []
    for port, check_id in checks:
        if check_id is None:
            continue
        check = records[check_id]
        edge = _edge(
            f"{node_id}-{port}",
            check.producer_node_id,
            check.port,
            node_id,
            port,
            {"record_id": check_id, "record_type": "check_result", "schema": "CheckResult"},
        )
        edge["required"] = required
        edges.append(edge)
    _apply_patch(
        run,
        [{"op": "create_node", "node": node}, *edges],
        proposer="planner-test",
        patch_id=node_id,
    )


def _two_closed_units_with_checks() -> tuple[UnitRun, list[str]]:
    run, check_ids = _two_closed_units()
    return run.fork(), list(check_ids)


@cache
def _two_closed_units() -> tuple[UnitRun, list[str]]:
    run = started_run(steps=2, checks=("lint",))
    check_nodes = []
    for index in (1, 2):
        worker = f"worker-s-{index:02d}-t-{index:02d}"
        verifier = f"verifier-s-{index:02d}-t-{index:02d}"
        check = f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint"
        assert worker in run.tick(base_snapshot_id="baseline")
        assert not rejections(run.deliver(worker))
        assert {verifier, check} <= set(run.tick(base_snapshot_id="baseline"))
        assert not rejections(run.deliver(verifier, verdict="pass"))
        assert not rejections(run.deliver(check, verdict="pass"))
        assert run.unit_for(worker).unit.status == "closed"
        check_nodes.append(check)
    records = output_record_payloads_view(run.projection)
    check_ids = [
        next(
            record_id
            for record_id, record in records.items()
            if record.record_type == "check_result" and record.producer_node_id == check_node
        )
        for check_node in check_nodes
    ]
    return run, check_ids


@pytest.mark.parametrize("port", ["check_result", "check_result_probe"])
@pytest.mark.parametrize("selection", [None, "latest_accepted", "run_baseline"])
def test_final_audit_uses_snapshot_of_any_bound_check_input(
    port: str, selection: str | None
) -> None:
    run, audit, _ = _closed_unit_with_failed_audit()
    records = output_record_payloads_view(run.projection)
    check_id = input_bindings_for_node_view(run.projection, audit)[
        "dynamic_feature_acceptance"
    ].record_ids[0]
    check = records[check_id]
    checked_snapshot = check.value.execution_snapshot_id or check.value.base_snapshot_id
    assert checked_snapshot != "baseline"
    _add_check_audit(run, "audit-alias", [(port, check_id)], selection=selection)
    assert input_bindings_for_node_view(run.projection, "audit-alias")[port].record_ids == [
        check_id
    ]

    selected = _selected_audit_snapshot(run, "audit-alias")
    grants = run.tick(base_snapshot_id="baseline")
    if selection == "run_baseline":
        assert selected is None
        assert "audit-alias" not in grants
        assert "audit-alias" not in run.leases
    else:
        assert selected == checked_snapshot
        assert "audit-alias" not in grants
        assert "audit-alias" not in run.leases


@pytest.mark.parametrize("port", ["check_result", "check_result_probe"])
def test_final_audit_defers_when_a_required_check_is_unbound(port: str) -> None:
    run, _, _ = _closed_unit_with_failed_audit()
    _add_check_audit(run, "audit-unbound", [(port, None)])
    assert "audit-unbound" not in run.tick(base_snapshot_id="baseline")
    assert "audit-unbound" not in run.leases


@pytest.mark.parametrize(
    "port", ["dynamic_feature_acceptance", "check_result", "check_result_probe"]
)
def test_final_audit_allows_an_unbound_optional_check(port: str) -> None:
    run, audit, _ = _closed_unit_with_failed_audit()
    check_id = input_bindings_for_node_view(run.projection, audit)[
        "dynamic_feature_acceptance"
    ].record_ids[0]
    check = output_record_payloads_view(run.projection)[check_id]
    _add_check_audit(run, "audit-optional", [(port, None)], required=False)
    edge = _edge(
        "optional-check-edge",
        check.producer_node_id,
        check.port,
        "audit-optional",
        port,
        {
            "record_id": "different-check-record",
            "record_type": "check_result",
            "schema": "CheckResult",
        },
    )
    edge["required"] = False
    _apply_patch(run, [edge], proposer="planner-test", patch_id="optional-edge")
    assert port not in input_bindings_for_node_view(run.projection, "audit-optional")
    assert _selected_audit_snapshot(run, "audit-optional") == (
        check.value.execution_snapshot_id or check.value.base_snapshot_id
    )
    assert "audit-optional" not in run.tick(base_snapshot_id="baseline")
    assert "audit-optional" not in run.leases


@pytest.mark.parametrize("port", ["check_result", "check_result_probe"])
def test_final_audit_respects_an_optional_check_when_it_is_bound(port: str) -> None:
    run, audit, _ = _closed_unit_with_failed_audit()
    check_id = input_bindings_for_node_view(run.projection, audit)[
        "dynamic_feature_acceptance"
    ].record_ids[0]
    check = output_record_payloads_view(run.projection)[check_id]
    _add_check_audit(run, "audit-optional-bound", [(port, check_id)], required=False)
    assert input_bindings_for_node_view(run.projection, "audit-optional-bound")[
        port
    ].record_ids == [check_id]
    assert _selected_audit_snapshot(run, "audit-optional-bound") == (
        check.value.execution_snapshot_id or check.value.base_snapshot_id
    )
    assert "audit-optional-bound" not in run.tick(base_snapshot_id="baseline")
    assert "audit-optional-bound" not in run.leases


@pytest.mark.parametrize("reverse", [False, True])
def test_final_audit_rejects_incompatible_check_input_snapshots(reverse: bool) -> None:
    run, check_ids = _two_closed_units_with_checks()
    records = output_record_payloads_view(run.projection)
    snapshots = [
        records[check_id].value.execution_snapshot_id or records[check_id].value.base_snapshot_id
        for check_id in check_ids
    ]
    assert snapshots[0] != snapshots[1]
    if reverse:
        check_ids.reverse()
    _add_check_audit(
        run,
        "audit-ambiguous",
        [("check_result_first", check_ids[0]), ("check_result_second", check_ids[1])],
    )
    bindings = input_bindings_for_node_view(run.projection, "audit-ambiguous")
    assert {binding.record_ids[0] for binding in bindings.values()} == set(check_ids)
    assert "audit-ambiguous" not in run.tick(base_snapshot_id="baseline")
    assert "audit-ambiguous" not in run.leases


def test_final_audit_accepts_multiple_checks_on_the_same_snapshot() -> None:
    run = started_run(steps=1, checks=("lint", "unit"))
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check_nodes = [f"check-s-01-t-01-auto_verify-{name}" for name in ("lint", "unit")]
    assert worker in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(worker))
    assert {verifier, *check_nodes} <= set(run.tick(base_snapshot_id="baseline"))
    assert not rejections(run.deliver(verifier, verdict="pass"))
    for check_node in check_nodes:
        assert not rejections(run.deliver(check_node, verdict="pass"))
    assert run.unit_for(worker).unit.status == "closed"
    records = output_record_payloads_view(run.projection)
    check_ids = [
        next(
            record_id
            for record_id, record in records.items()
            if record.record_type == "check_result" and record.producer_node_id == check_node
        )
        for check_node in check_nodes
    ]
    check = records[check_ids[0]]
    checked_snapshot = check.value.execution_snapshot_id or check.value.base_snapshot_id
    assert checked_snapshot == (
        records[check_ids[1]].value.execution_snapshot_id
        or records[check_ids[1]].value.base_snapshot_id
    )
    _add_check_audit(
        run,
        "audit-consistent",
        [("check_result_first", check_ids[0]), ("check_result_second", check_ids[1])],
    )
    assert _selected_audit_snapshot(run, "audit-consistent") == checked_snapshot
    assert "audit-consistent" not in run.tick(base_snapshot_id="baseline")
    _add_check_audit(
        run,
        "audit-consistent-canonical",
        [
            ("dynamic_feature_acceptance", check_ids[0]),
            ("check_result_first", check_ids[0]),
            ("check_result_second", check_ids[1]),
        ],
    )
    assert "audit-consistent-canonical" in run.tick(base_snapshot_id="baseline")
    assert run.leases["audit-consistent-canonical"]["base_snapshot_id"] == checked_snapshot


def test_final_acceptance_is_authoritative_with_an_older_check_as_context() -> None:
    run, check_ids = _two_closed_units_with_checks()
    records = output_record_payloads_view(run.projection)
    final_check = records[check_ids[1]]
    _add_check_audit(
        run,
        "audit-with-history",
        [("dynamic_feature_acceptance", check_ids[1]), ("check_result_earlier", check_ids[0])],
        selection="latest_accepted",
    )
    bindings = input_bindings_for_node_view(run.projection, "audit-with-history")
    assert bindings["dynamic_feature_acceptance"].record_ids == [check_ids[1]]
    assert bindings["check_result_earlier"].record_ids == [check_ids[0]]
    assert "audit-with-history" in run.tick(base_snapshot_id="baseline")
    assert run.leases["audit-with-history"]["base_snapshot_id"] == (
        final_check.value.execution_snapshot_id or final_check.value.base_snapshot_id
    )


def test_final_audit_rejects_a_check_from_a_different_accepted_snapshot() -> None:
    run, check_ids = _two_closed_units_with_checks()
    _add_check_audit(
        run, "audit-foreign", [("check_result_probe", check_ids[0])], selection="latest_accepted"
    )
    assert input_bindings_for_node_view(run.projection, "audit-foreign")[
        "check_result_probe"
    ].record_ids == [check_ids[0]]
    assert "audit-foreign" not in run.tick(base_snapshot_id="baseline")
    assert "audit-foreign" not in run.leases


@pytest.mark.parametrize(
    "port", ["dynamic_feature_acceptance", "check_result", "check_result_probe"]
)
@pytest.mark.parametrize("selection", [None, "accepted_region"])
@pytest.mark.parametrize("check_index", [0, 1], ids=["earlier-check", "latest-check"])
def test_run_wide_final_audit_uses_only_the_latest_accepted_tree(
    port: str, selection: str | None, check_index: int
) -> None:
    run, check_ids = _two_closed_units_with_checks()
    records = output_record_payloads_view(run.projection)
    check = records[check_ids[check_index]]
    checked_snapshot = check.value.execution_snapshot_id or check.value.base_snapshot_id
    latest = records[check_ids[1]]
    latest_snapshot = latest.value.execution_snapshot_id or latest.value.base_snapshot_id
    assert checked_snapshot and latest_snapshot
    if check_index == 0:
        assert checked_snapshot != latest_snapshot
    region = run.unit_for(f"worker-s-{check_index + 1:02d}-t-{check_index + 1:02d}").unit_id
    _add_check_audit(
        run,
        "audit-check",
        [(port, check_ids[check_index])],
        selection=selection,
        selection_region=region if selection == "accepted_region" else None,
    )
    assert input_bindings_for_node_view(run.projection, "audit-check")[port].record_ids == [
        check_ids[check_index]
    ]

    selected = _selected_audit_snapshot(run, "audit-check")
    grants = run.tick(base_snapshot_id="baseline")
    if check_index == 0:
        assert selected is None
        assert "audit-check" not in grants
        assert "audit-check" not in run.leases
    elif port != "dynamic_feature_acceptance":
        assert selected == latest_snapshot
        assert "audit-check" not in grants
        assert "audit-check" not in run.leases
    else:
        assert selected == latest_snapshot
        assert "audit-check" in grants
        assert run.leases["audit-check"]["base_snapshot_id"] == latest_snapshot


@pytest.mark.parametrize(
    "selection,region_index,should_run",
    [
        (None, None, True),
        ("latest_accepted", None, True),
        ("run_baseline", None, False),
        ("accepted_region", 0, False),
        ("accepted_region", 1, True),
    ],
    ids=["implicit", "latest", "baseline", "earlier-region", "latest-region"],
)
def test_run_wide_final_audit_without_check_uses_latest_accepted_tree(
    selection: str | None, region_index: int | None, should_run: bool
) -> None:
    run, check_ids = _two_closed_units_with_checks()
    latest = output_record_payloads_view(run.projection)[check_ids[1]]
    latest_snapshot = latest.value.execution_snapshot_id or latest.value.base_snapshot_id
    assert latest_snapshot and latest_snapshot != "baseline"
    region = (
        run.unit_for(f"worker-s-{region_index + 1:02d}-t-{region_index + 1:02d}").unit_id
        if region_index is not None
        else None
    )
    _add_check_audit(run, "audit-no-check", [], selection=selection, selection_region=region)

    selected = _selected_audit_snapshot(run, "audit-no-check")
    grants = run.tick(base_snapshot_id="baseline")
    if should_run:
        assert selected == latest_snapshot
    else:
        assert selected is None
    assert "audit-no-check" not in grants
    assert "audit-no-check" not in run.leases


@pytest.mark.parametrize("selection", [None, "run_baseline"])
def test_run_wide_final_audit_without_accepted_snapshots_uses_baseline(
    selection: str | None,
) -> None:
    run = started_run(steps=1, task_units=False)
    _add_check_audit(run, "audit-baseline", [], selection=selection)

    assert _selected_audit_snapshot(run, "audit-baseline") == "baseline"
    grants = run.tick(base_snapshot_id="baseline")
    assert "audit-baseline" not in grants
    assert "worker-s-01-t-01" in grants


def test_final_audit_does_not_use_a_check_from_a_replaced_revision() -> None:
    run = started_run(steps=1, checks=("lint",))
    worker, verifier = "worker-s-01-t-01", "verifier-s-01-t-01"
    check = "check-s-01-t-01-auto_verify-lint"
    assert worker in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(worker))
    assert {verifier, check} <= set(run.tick(base_snapshot_id="baseline"))
    assert not rejections(run.deliver(check, verdict="pass"))
    records = output_record_payloads_view(run.projection)
    stale_id = next(
        record_id
        for record_id, record in records.items()
        if record.record_type == "check_result" and record.producer_node_id == check
    )
    assert not rejections(run.deliver(verifier, verdict="fail"))
    assert run.unit_for(worker).unit.revision == 2

    assert worker in run.tick(base_snapshot_id="baseline")
    assert not rejections(run.deliver(worker))
    assert {verifier, check} <= set(run.tick(base_snapshot_id="baseline"))
    assert not rejections(run.deliver(check, verdict="pass"))
    assert not rejections(run.deliver(verifier, verdict="pass"))
    assert run.unit_for(worker).unit.status == "closed"
    _add_check_audit(run, "audit-stale-alias", [("check_result_stale", stale_id)])

    assert "check_result_stale" not in input_bindings_for_node_view(
        run.projection, "audit-stale-alias"
    )
    assert "audit-stale-alias" not in run.tick(base_snapshot_id="baseline")
    assert "audit-stale-alias" not in run.leases


def _repaired_and_reaudited(new_audit_outcome: str) -> tuple[UnitRun, str]:
    run, failure_id = _repaired_unit_with_leased_reaudit()
    run = run.fork()
    replacement = "audit-replacement"
    lease = run.leases.pop(replacement)
    report = _verification_record(
        replacement, "audit-region", "corrected-candidate-record", "REQ-1", new_audit_outcome
    )
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(replacement, lease, len(run.events) - 1, [report])
        )
    )
    return run, failure_id


@cache
def _repaired_unit_with_leased_reaudit() -> tuple[UnitRun, str]:
    run, audit, failure_id = _closed_unit_with_failed_audit()
    worker = "worker-s-01-t-01"
    facts = run.unit_for(worker)
    records = output_record_payloads_view(run.projection)
    failed = records[failure_id]
    old_check_id = next(
        record_id
        for record_id in failed.evaluated_record_ids
        if (record := records.get(record_id)) is not None and record.record_type == "check_result"
    )
    old_check_node = records[old_check_id].producer_node_id
    recovery = next(
        node_id
        for node_id in run.tick(base_snapshot_id="baseline")
        if (node_payload_view(run.projection, node_id) or {}).get("recovery_of_record_id")
        == failure_id
    )
    lease = run.leases[recovery]
    gap_id = "classified-gap-" + str(lease["execution_id"])
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="fix", candidate_id="candidate-fix"
    )["ops"]
    validation = instantiate_horizon_template("validation_region", region_id="fix")["ops"]
    fixworker = implementation[0]["node"]["node_id"]
    fixverifier = validation[0]["node"]["node_id"]
    fixcheck = "check-corrected-final"
    replacement = "audit-replacement"
    implementation[0]["node"].update(
        semantic_stage="corrective_work",
        base_snapshot_selection="rejected_candidate",
        base_snapshot_candidate_id=failed.candidate_id,
        failed_candidate_id=failed.candidate_id,
        failed_verification_record_id=failure_id,
        declared_batch_id="batch-1",
        correction_trigger="failed_final_audit",
        evidence_check_record_ids=[old_check_id],
        failed_check_record_ids=[],
        classified_gap_record_id=gap_id,
    )
    validation[0]["node"].update(
        semantic_stage="corrective_work",
        failed_candidate_id=failed.candidate_id,
        declared_batch_id="batch-1",
        base_snapshot_selection="candidate_under_test",
    )
    _apply_patch(
        run,
        [
            *implementation,
            *validation,
            _edge(
                "failure-to-fix",
                audit,
                "verification_report",
                fixworker,
                "verification_report",
                {
                    "record_id": failure_id,
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            ),
            _edge(
                "old-check-to-fix",
                old_check_node,
                "check_result",
                fixworker,
                "check_result",
                {
                    "record_id": old_check_id,
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
            _edge(
                "gap-to-fix",
                recovery,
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
            {
                "op": "create_node",
                "node": {
                    "node_id": fixcheck,
                    "kind": "check",
                    "role": "batch_check",
                    "state": "planned",
                    "task_region_id": "fix",
                    "base_snapshot_selection": "candidate_under_test",
                    "command_definition": {"argv": ["true"]},
                },
            },
            _edge(
                "corrected-candidate-to-check",
                fixworker,
                "candidate",
                fixcheck,
                "candidate_under_test",
                {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            ),
            {
                "op": "create_node",
                "node": {
                    "node_id": replacement,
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
                "replacement-report",
                fixverifier,
                "verification_report",
                replacement,
                "verification_report_batch_1",
                {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            ),
            _edge(
                "replacement-requirement",
                "requirement-s-01-t-01-req-1",
                "requirement",
                replacement,
                "requirement_1",
                {
                    "record_type": "requirement_record",
                    "schema": "RequirementRecord",
                },
            ),
            _edge(
                "replacement-check",
                fixcheck,
                "check_result",
                replacement,
                "dynamic_feature_acceptance",
                {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
        ],
        proposer=recovery,
        patch_id="repair-and-reaudit",
    )
    gap = {
        "record_id": gap_id,
        "record_kind": "output",
        "record_type": "classified_gap",
        "producer_node_id": recovery,
        "port": "classified_gap",
        "schema": "GapClassification",
        "value": {
            "milestone_kind": "gap_analysis",
            "classification": "corrective_work_required",
            "source": "accepted_gap_planner_patch",
            "task_region_id": facts.unit_id,
            "attempt_number": 1,
        },
        "provenance": {"evaluated_record_ids": [failure_id, old_check_id]},
    }
    run.leases.pop(recovery)
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(recovery, lease, len(run.events) - 1, [gap])
        )
    )

    assert fixworker in run.tick(base_snapshot_id="baseline")
    lease = run.leases.pop(fixworker)
    corrected_unit = run.unit_for(fixworker)
    corrected_id = "corrected-candidate-record"
    candidate = _worker_records(
        fixworker,
        corrected_unit.unit_id,
        1,
        lease,
        len(run.events),
        corrected_unit.unit.current_candidate_id,
        None,
    )
    candidate[0]["record_id"] = corrected_id
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(fixworker, lease, len(run.events) - 1, candidate)
        )
    )
    assert {fixcheck, fixverifier} <= set(run.tick(base_snapshot_id="baseline"))
    lease = run.leases.pop(fixverifier)
    report = _verification_record(
        fixverifier, corrected_unit.unit_id, corrected_id, "REQ-1", "pass"
    )
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(fixverifier, lease, len(run.events) - 1, [report])
        )
    )
    lease = run.leases.pop(fixcheck)
    check = _check_record(fixcheck, corrected_unit.unit_id, corrected_id, 1, lease, "pass")
    assert not rejections(
        run.command(
            "submit_callback", _callback_payload(fixcheck, lease, len(run.events) - 1, [check])
        )
    )
    assert run.unit_for(fixworker).unit.status == "closed"
    assert any(
        item.get("kind") == "failed_final_audit"
        for item in project_final_invariant_blockers(run.events, projection=run.projection)
    )

    assert replacement in run.tick(base_snapshot_id="baseline")
    assert run.leases[replacement]["base_snapshot_id"] == candidate[1]["snapshot_id"]
    return run, failure_id


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_only_a_passing_replacement_audit_on_the_corrected_snapshot_clears_failure(
    verdict: str,
) -> None:
    run, _ = _repaired_and_reaudited(verdict)
    blockers = project_final_invariant_blockers(run.events, projection=run.projection)
    if verdict == "pass":
        assert not any(item.get("kind") == "failed_final_audit" for item in blockers)
        assert not rejections(run.command("complete", {}))
        assert run_state(run.projection) == "completed"
    else:
        assert any(item.get("kind") == "failed_final_audit" for item in blockers)
        assert rejections(run.command("complete", {}))


def test_replayed_failed_classification_does_not_clear_final_audit() -> None:
    run, failure_id = _repaired_and_reaudited("pass")
    events = []
    changed = False
    for event in run.events:
        if (
            event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "check_result"
            and event.payload.get("producer_node_id") == "check-corrected-final"
        ):
            value = dict(event.payload["value"])
            value["classification"] = "tool_error"
            event = event.model_copy(update={"payload": {**event.payload, "value": value}})
            changed = True
        events.append(event)
    assert changed

    projection = build_projection(events)
    blockers = project_final_invariant_blockers(events, projection=projection)

    assert any(
        item.get("kind") == "failed_final_audit" and failure_id in item.get("support_ids", [])
        for item in blockers
    )
