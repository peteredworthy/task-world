"""Diagnostic joined evidence remains immutable and outside probe serialization."""

import json
from dataclasses import FrozenInstanceError

import pytest
from pydantic import ValidationError

from orchestrator.config import RunStatus
from orchestrator.graph import (
    ReliablePlanJoinedCaseObservation,
    ReliablePlanJoinedCaseQualification,
    canonical_decision_v1_joined_case_manifest,
)
from orchestrator.graph_runtime import FrozenEvaluationProbeResult, ReliablePlanJoinedCaseRun

FROZEN_PROBE_TEST = (
    "tests/integration/test_frozen_model_evaluation_api_probe.py::"
    "test_five_frozen_cases_reach_exact_api_oracle_outcomes_without_a_model"
)


def _joined_evidence() -> ReliablePlanJoinedCaseRun:
    manifest = canonical_decision_v1_joined_case_manifest()
    observations = []
    for case in manifest.cases:
        completed = case.expected_outcome == "completed"
        observations.append(
            ReliablePlanJoinedCaseObservation(
                case_id=case.case_id,
                run_id=f"run-{case.case_id}",
                outcome=case.expected_outcome,
                passed=True,
                false_acceptance=False,
                intervention_recorded=False,
                evidence=(f"observed {case.case_id}",),
                contract_identity=manifest.contract_identity,
                finalized_execution_count=1 if completed else 0,
                active_lease_count=0,
                suspended_lease_count=0,
                owned_process_count=0,
                pending_outbox_count=0,
                candidate_paths=("output.txt",) if completed else (),
                exact_candidate=completed,
                clean_checkout=True,
                graph_state="completed" if completed else None,
                workflow_status=RunStatus.COMPLETED if completed else None,
            )
        )
    observed = tuple(observations)
    return ReliablePlanJoinedCaseRun(
        qualification=ReliablePlanJoinedCaseQualification(manifest=manifest, observations=observed),
        observations=observed,
    )


def test_joined_evidence_is_immutable_and_excluded_from_probe_serialization() -> None:
    evidence = _joined_evidence()
    result = FrozenEvaluationProbeResult(
        workspace="/disposable/workspace",
        batch_reference="batch-reference",
        cases=(),
        joined_run=evidence,
    )
    assert result.joined_run == evidence
    assert "joined_run" not in result.model_dump()
    assert "joined_run" not in json.loads(result.model_dump_json())
    assert "joined_run" not in result.model_dump(include={"joined_run"})
    with pytest.raises(FrozenInstanceError):
        evidence.observations = ()
    with pytest.raises(ValidationError):
        evidence.observations[0].run_id = "changed"
    with pytest.raises(ValidationError):
        evidence.qualification.manifest.cases[0].name = "changed"


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        ((), False),
        (
            (
                "tests/integration/test_reliable_plan_product_path_qualification.py::"
                "test_joined_decision_v1_correction_and_failure_cases_are_bounded",
            ),
            False,
        ),
        ((FROZEN_PROBE_TEST,), True),
        ((f"{FROZEN_PROBE_TEST}@decision_v1_joined_run",), True),
        ((f"{FROZEN_PROBE_TEST}_variant",), False),
    ],
)
def test_frozen_probe_is_reused_only_when_selected(
    selected: tuple[str, ...], expected: bool
) -> None:
    from tests.qualification_selection import frozen_probe_selected

    assert frozen_probe_selected(selected) is expected


def test_frozen_probe_is_first_and_sharing_requires_a_common_worker() -> None:
    from tests.qualification_selection import frozen_probe_selected, qualification_order

    joined = "tests/integration/test_reliable_plan_product_path_qualification.py::test_joined"
    recovery = "tests/integration/test_recovery_worktree_metadata.py::test_recovery"
    selected = [joined, recovery, f"{FROZEN_PROBE_TEST}@decision_v1_joined_run"]
    assert sorted(selected, key=qualification_order) == [selected[2], joined, recovery]
    assert frozen_probe_selected(selected, grouped_or_serial=True)
    assert not frozen_probe_selected(selected, grouped_or_serial=False)


@pytest.mark.xdist_group("diagnostic-sharing-config")
def test_sharing_detects_actual_worker_grouping(request: pytest.FixtureRequest) -> None:
    from tests.qualification_selection import grouped_or_serial

    if hasattr(request.config, "workerinput"):
        assert grouped_or_serial(request.config) == request.node.nodeid.endswith(
            "@diagnostic-sharing-config"
        )
    else:
        assert grouped_or_serial(request.config)


def test_only_canonical_passing_joined_evidence_can_be_shared() -> None:
    from tests.qualification_selection import validated_joined_evidence

    evidence = _joined_evidence()
    assert validated_joined_evidence(evidence) is evidence

    cases = evidence.qualification.manifest.cases
    other_case = cases[0].model_copy(update={"name": "Different contract"})
    other_manifest = evidence.qualification.manifest.model_copy(
        update={"cases": (other_case, *cases[1:])}
    )
    other_qualification = evidence.qualification.model_copy(update={"manifest": other_manifest})
    with pytest.raises(ValueError, match="canonical joined manifest"):
        validated_joined_evidence(
            ReliablePlanJoinedCaseRun(
                qualification=other_qualification, observations=evidence.observations
            )
        )

    reversed_observations = tuple(reversed(evidence.observations))
    reordered_qualification = ReliablePlanJoinedCaseQualification(
        manifest=evidence.qualification.manifest, observations=reversed_observations
    )
    with pytest.raises(ValueError, match="canonical order"):
        validated_joined_evidence(
            ReliablePlanJoinedCaseRun(
                qualification=reordered_qualification, observations=reversed_observations
            )
        )

    failed = evidence.observations[0].model_copy(update={"passed": False})
    failed_observations = (failed, *evidence.observations[1:])
    failed_qualification = ReliablePlanJoinedCaseQualification(
        manifest=evidence.qualification.manifest, observations=failed_observations
    )
    with pytest.raises(ValueError, match="must pass"):
        validated_joined_evidence(
            ReliablePlanJoinedCaseRun(
                qualification=failed_qualification, observations=failed_observations
            )
        )
