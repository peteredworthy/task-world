"""A preexisting wildcard final check must respect later selected plan order."""

import copy

import pytest

from orchestrator.graph import (
    accepted_declared_batch_ids,
    compile_routine,
    file_state_records_view,
    input_bindings_for_node_view,
    node_payload_view,
    output_record_payloads_view,
)
from tests.unit.graph_task_unit_harness import UnitRun, rejections, unit_routine
from tests.unit.graph_test_utils import event
from tests.unit.test_graph_candidate_identity_collisions import _apply_patch, _edge
from tests.unit.test_reliable_plan_region_constructor import _plan_record, _schema_record


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "subset",
        "complete",
        "complete-implicit",
        "reverse",
        "ambiguous-implicit",
        "ambiguous-declared",
        "no-plan",
    ],
)
def test_preexisting_wildcard_final_check_respects_later_plan(case: str) -> None:
    run = UnitRun(unit_routine(steps=2, checks=("lint",)), task_units=False)
    compiled = compile_routine(run.routine, run.clock, run.ids, run_id=run.run_id, task_units=False)
    members = {
        node_id: f"batch-{index}"
        for index in (1, 2)
        for node_id in (
            f"worker-s-{index:02d}-t-{index:02d}",
            f"verifier-s-{index:02d}-t-{index:02d}",
            f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint",
        )
    }
    seeded = []
    for item in compiled:
        batch_id = (
            members.get(item.payload.get("node_id")) if item.event_type == "node_created" else None
        )
        if batch_id is not None:
            payload = {
                **item.payload,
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
            item = item.model_copy(update={"payload": payload})
        seeded.append(item)
    plan = copy.deepcopy(_plan_record())
    plan["value"]["source_record_ids"] = []
    for kind, payload in (
        ("output_record_accepted", _schema_record()),
        (
            "node_created",
            {
                "node_id": "worker-discovery",
                "kind": "worker",
                "state": "completed",
                "outputs": [
                    {
                        "port": "semantic_artifact",
                        "direction": "output",
                        "schema": "SemanticArtifact",
                    }
                ],
            },
        ),
        (
            "node_created",
            {
                "node_id": "verifier-plan",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "semantic_stage": "plan_verification",
                "inputs": [
                    {
                        "port": "semantic_artifact",
                        "direction": "input",
                        "schema": "SemanticArtifact",
                        "required": True,
                    }
                ],
            },
        ),
        ("output_record_accepted", plan),
    ):
        seeded.append(event(kind, payload, position=-1).model_copy(update={"run_id": run.run_id}))
    if case.startswith("ambiguous"):
        alternative = copy.deepcopy(plan)
        alternative["record_id"] = "accepted-plan-reversed"
        alternative["producer_node_id"] = "alternative-discovery"
        alternative["value"]["content"]["batches"].reverse()
        for kind, payload in (
            (
                "node_created",
                {
                    "node_id": "alternative-discovery",
                    "kind": "worker",
                    "state": "completed",
                    "outputs": [
                        {
                            "port": "semantic_artifact",
                            "direction": "output",
                            "schema": "SemanticArtifact",
                        }
                    ],
                },
            ),
            (
                "node_created",
                {
                    "node_id": "alternative-plan-verifier",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "planned",
                    "semantic_stage": "plan_verification",
                    "inputs": [
                        {
                            "port": "semantic_artifact",
                            "direction": "input",
                            "schema": "SemanticArtifact",
                            "required": True,
                        }
                    ],
                },
            ),
            ("output_record_accepted", alternative),
        ):
            seeded.append(
                event(kind, payload, position=-1).model_copy(update={"run_id": run.run_id})
            )
    assert not rejections(run.command("seed_compiled_events", {"events": seeded}))
    assert not rejections(run.command("accept_run", {}))
    assert not rejections(run.command("start", {}))
    assert accepted_declared_batch_ids(run.projection) == set()
    first_candidate = node_payload_view(run.projection, "worker-s-01-t-01")["candidate_id"]
    first_report_id = f"verification-verifier-s-01-t-01-{first_candidate}"
    partial = case in {"partial", "subset", "no-plan"}
    if partial:
        inputs = [
            {
                "port": "verification_evidence",
                "direction": "input",
                "schema": "VerificationReport",
                "required": True,
            }
        ]
        report_edges = [
            {
                "op": "create_edge",
                "edge_id": "early-wildcard-report",
                "from_node_id": "*",
                "from_node_kind": "verifier",
                "from_node_role": "verifier",
                "from_port": "verification_report",
                "to_node_id": "early-final-check",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "record_id": first_report_id,
                    "outcome": "passed",
                },
            }
        ]
    else:
        inputs = [
            {
                "port": f"verification_report_batch_{index}",
                "direction": "input",
                "schema": "VerificationReport",
                "required": True,
            }
            for index in (1, 2)
        ]
        report_edges = [
            _edge(
                f"early-report-batch-{index}",
                f"verifier-s-{index:02d}-t-{index:02d}",
                "verification_report",
                "early-final-check",
                f"verification_report_batch_{index}",
                {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            )
            for index in (1, 2)
        ]
    final_node = {
        "node_id": "early-final-check",
        "kind": "check",
        "role": "acceptance_gate",
        "semantic_stage": "final_acceptance",
        "state": "planned",
        "command_definition": {"argv": ["true"]},
        "inputs": inputs,
    }
    if case in {"complete", "reverse", "ambiguous-declared", "subset"}:
        final_node["declared_batch_ids"] = (
            ["batch-1"]
            if case == "subset"
            else ["batch-2", "batch-1"]
            if case == "reverse"
            else ["batch-1", "batch-2"]
        )
    _apply_patch(
        run,
        [
            {"op": "create_node", "node": final_node},
            *report_edges,
            *[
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
        ],
        proposer="planner-test",
        patch_id="early-wildcard-final-check",
    )

    def lease(node_id: str) -> None:
        result = run.command(
            "schedule_tick",
            {"base_snapshot_id": "baseline", "max_grants": 1, "priorities": {node_id: 100}},
        )
        granted = next(
            item
            for item in result.events
            if item.event_type == "lease_granted" and item.payload.get("node_id") == node_id
        )
        run.leases[node_id] = dict(granted.payload)
        assert not rejections(
            run.command(
                "acknowledge_start",
                {
                    "node_id": node_id,
                    "lease_id": granted.payload["lease_id"],
                    "lease_generation": granted.payload["generation"],
                    "execution_id": granted.payload["execution_id"],
                },
            )
        )

    for index in (1, 2):
        for node_id in (
            f"worker-s-{index:02d}-t-{index:02d}",
            f"check-s-{index:02d}-t-{index:02d}-auto_verify-lint",
            f"verifier-s-{index:02d}-t-{index:02d}",
        ):
            lease(node_id)
            assert not rejections(run.deliver(node_id, verdict="pass"))
    bound = input_bindings_for_node_view(run.projection, "early-final-check")
    if partial:
        assert bound["verification_evidence"].record_ids == [first_report_id]
    if case != "no-plan":
        selections = [
            _edge(
                "select-plan-after-check",
                "worker-discovery",
                "semantic_artifact",
                "verifier-plan",
                "semantic_artifact",
                {
                    "record_type": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "record_id": "accepted-plan",
                },
            )
        ]
        if case.startswith("ambiguous"):
            selections.append(
                _edge(
                    "select-alternative-plan",
                    "alternative-discovery",
                    "semantic_artifact",
                    "alternative-plan-verifier",
                    "semantic_artifact",
                    {
                        "record_type": "semantic_artifact",
                        "schema": "SemanticArtifact",
                        "record_id": "accepted-plan-reversed",
                    },
                )
            )
        _apply_patch(
            run,
            selections,
            proposer="planner-test",
            patch_id="select-plan-after-check",
        )
        assert accepted_declared_batch_ids(run.projection) == {"batch-1", "batch-2"}
    scheduled = run.command(
        "schedule_tick",
        {"base_snapshot_id": "baseline", "max_grants": 1, "priorities": {"early-final-check": 100}},
    )
    grants = [
        item
        for item in scheduled.events
        if item.event_type == "lease_granted" and item.payload.get("node_id") == "early-final-check"
    ]
    if case in {"partial", "subset", "reverse", "ambiguous-implicit", "ambiguous-declared"}:
        assert not grants, [(item.event_type, item.payload) for item in scheduled.events]
    else:
        assert len(grants) == 1, [(item.event_type, item.payload) for item in scheduled.events]
        report_id = (
            first_report_id
            if case == "no-plan"
            else bound["verification_report_batch_2"].record_ids[0]
        )
        report = output_record_payloads_view(run.projection)[report_id]
        snapshot = file_state_records_view(run.projection)[
            report.file_state_record_ids[0]
        ].snapshot_id
        assert grants[0].payload["base_snapshot_id"] == snapshot
