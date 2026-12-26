"""Joined evidence qualifies only a healthy runtime and stays out of serialization."""

import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from orchestrator.graph import canonical_decision_v1_joined_case_manifest
from orchestrator.graph_runtime import (
    FrozenEvaluationProbeResult,
    ReliablePlanScenarioAssertionError,
)
from tests.qualification_evidence import scripted_joined_run


async def test_joined_evidence_is_immutable_and_excluded_from_probe_serialization(
    tmp_path: Path,
) -> None:
    evidence = await scripted_joined_run(tmp_path)
    result = FrozenEvaluationProbeResult(
        workspace="/disposable/workspace",
        batch_reference="batch-reference",
        cases=(),
        joined_run=evidence,
        cross_batch_isolation={
            "successful_run_id": "kept",
            "cancelled_run_id": "cancelled",
            "simultaneously_owned": True,
            "successful_run_owned_after_cancel": True,
            "cancelled_run_owner_drained": True,
            "cancelled_run_durably_settled": True,
        },
        post_stop_admission={
            "batch_reference": "next-batch",
            "run_id": "next",
            "durably_settled": True,
        },
    )
    assert result.joined_run == evidence
    in_process_only = {"joined_run", "cross_batch_isolation", "post_stop_admission"}
    assert not in_process_only & set(result.model_dump())
    assert not in_process_only & set(json.loads(result.model_dump_json()))
    assert result.model_dump(include=in_process_only) == {}
    with pytest.raises(FrozenInstanceError):
        evidence.observations = ()
    with pytest.raises(ValidationError):
        evidence.observations[0].run_id = "changed"
    with pytest.raises(ValidationError):
        evidence.qualification.manifest.cases[0].name = "changed"


async def test_joined_cases_qualify_in_manifest_order_with_their_recorded_causes(
    tmp_path: Path,
) -> None:
    run = await scripted_joined_run(tmp_path)
    manifest = canonical_decision_v1_joined_case_manifest()
    assert run.qualification.qualified
    assert run.qualification.manifest == manifest
    assert run.qualification.observations == run.observations
    assert [item.case_id for item in run.observations] == [case.case_id for case in manifest.cases]
    assert [item.outcome for item in run.observations] == [
        case.expected_outcome for case in manifest.cases
    ]
    assert not any(item.false_acceptance for item in run.observations)
    by_id = {
        item.case_id: item
        for item in type(run.qualification)
        .model_validate_json(run.qualification.model_dump_json())
        .observations
    }
    assert by_id["correction"].intervention_recorded
    assert by_id["blocked"].unfinished_node_ids
    assert "outcome_cause=required_operator_input_absent" in by_id["blocked"].evidence
    # Compatibility is a control that never executes a model node.
    assert by_id["compatibility"].intentionally_unexecuted_node_ids == ("model-evaluation-node",)
    assert by_id["compatibility"].unfinished_node_ids == ()


@pytest.mark.parametrize(
    ("case_id", "observed"),
    [
        ("blocked", {"outcome": "completed"}),
        ("blocked", {"workflow_status": "active"}),
        ("blocked", {"graph_state": "active"}),
        ("cancellation_restart", {"owned_process_count": 1}),
        ("correction", {"outcome_cause": "typed_plan_completed_without_intervention"}),
        ("defective_verifier", {"outcome_cause": "mandatory_candidate_check_failed_and_escalated"}),
        ("defective_candidate", {"active_lease_count": 1}),
        ("dependent_batches", {"suspended_lease_count": 1}),
        ("dependent_batches", {"pending_outbox_count": 1}),
        ("single_batch", {"exact_candidate": False}),
        ("single_batch", {"clean_checkout": False}),
        ("single_batch", {"unfinished_node_ids": ("worker",)}),
        ("smoke", {"finalized_execution_count": 0}),
        ("smoke", {"graph_state": "paused"}),
        ("smoke", {"workflow_status": "paused"}),
    ],
)
async def test_one_unhealthy_joined_case_refuses_the_qualification(
    tmp_path: Path, case_id: str, observed: dict[str, Any]
) -> None:
    with pytest.raises(ReliablePlanScenarioAssertionError):
        await scripted_joined_run(tmp_path, **{case_id: observed})
