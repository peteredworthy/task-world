"""Joined decision-v1 evidence for tests that need a qualification, not its proof."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator.config import RunStatus
from orchestrator.graph import (
    ReliablePlanScenarioManifest,
    canonical_decision_v1_joined_case_manifest,
)
from orchestrator.graph_runtime import (
    JoinedDriverEvidence,
    ReliablePlanJoinedCaseRun,
    ReliablePlanQualificationRun,
    qualify_reliable_plan_joined_run,
    run_reliable_plan_joined_cases,
)

_CAUSES = {
    "plan-amendment": "revised_plan_independently_verified_and_completed",
    "correction": "failed_check_repaired_by_accepted_corrective_work",
    "blocked": "required_operator_input_absent",
    "cancellation-restart": "runner_shutdown_recovered_then_cancelled_after_restart",
    "defective-candidate": "mandatory_candidate_check_failed_and_escalated",
    "defective-verifier": "independent_verifier_failed_and_escalated",
}


def scripted_case_evidence(case_id: str, **changes: Any) -> JoinedDriverEvidence:
    """What a healthy runtime reports for this joined case, with any changes."""
    outcome = next(
        case.expected_outcome
        for case in canonical_decision_v1_joined_case_manifest().cases
        if case.case_id == case_id
    )
    completed = outcome == "completed"
    state = {"completed": "completed", "blocked": "paused", "cancelled": "cancelled"}[outcome]
    cause = _CAUSES.get(case_id, "typed_plan_completed_without_intervention")
    return JoinedDriverEvidence.model_validate(
        {
            "run_id": f"run-{case_id}",
            "outcome": outcome,
            "graph_state": state,
            "workflow_status": RunStatus(state),
            "finalized_execution_count": 7 if completed else 1,
            "active_lease_count": 0,
            "suspended_lease_count": 0,
            "owned_process_count": 0,
            "pending_outbox_count": 0,
            "candidate_paths": ("output.txt",) if completed else (),
            "exact_candidate": completed,
            "clean_checkout": True,
            "unfinished_node_ids": () if completed else ("worker",),
            "intervention_recorded": not completed or case_id == "correction",
            "outcome_cause": cause,
            "event_type_counts": {},
            "evidence": (f"observed {case_id}", f"outcome_cause={cause}"),
            **changes,
        }
    )


async def scripted_joined_run(root: Path, **changed: dict[str, Any]) -> ReliablePlanJoinedCaseRun:
    """Validate scripted case evidence as if the cases had been executed.

    ``changed`` maps a case (with ``_`` for ``-``) to the evidence fields to alter.
    """

    async def execute(_root: Path, case_ids: tuple[Any, ...]) -> dict[Any, JoinedDriverEvidence]:
        return {
            case_id: scripted_case_evidence(case_id, **changed.get(case_id.replace("-", "_"), {}))
            for case_id in case_ids
        }

    return await run_reliable_plan_joined_cases(
        canonical_decision_v1_joined_case_manifest(), root=root, execute=execute
    )


async def scripted_qualifier(
    manifest: ReliablePlanScenarioManifest, *, root: Path
) -> ReliablePlanQualificationRun:
    """Issue a decision-v1 qualification without running the joined cases."""
    return await qualify_reliable_plan_joined_run(
        manifest, await scripted_joined_run(root), root=root
    )
