"""Current decision-family protocol checks alongside the frozen product oracle.

The frozen oracle bytes remain immutable. This adapter preserves the original
single-batch no-intervention requirement as accepted decision families evolve.
"""

from __future__ import annotations

from typing import cast

from orchestrator.graph import (
    DecisionAnswerRecord,
    GraphProjection,
    SemanticArtifactRecord,
    governance_history_view,
    lifecycle_intervention_history_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime.evaluation_oracle import EvaluationOracleVerdict


def enforce_current_evaluation_protocol(
    verdict: EvaluationOracleVerdict,
    projection: GraphProjection,
) -> EvaluationOracleVerdict:
    """Refuse current accepted interventions without replacing frozen verdicts."""
    if verdict.case_id != "single-batch":
        return verdict
    records = output_record_payloads_view(projection).values()
    intervention = any(
        (
            isinstance(record, DecisionAnswerRecord)
            and record.value.answer.get("disposition")
            in {"corrective_work", "revise_plan", "plan_revision", "replace_plan", "escalate"}
        )
        or (
            isinstance(record, SemanticArtifactRecord)
            and record.value.semantic_role == "implementation_plan"
            and record.value.supersedes_record_id is not None
        )
        for record in records
    )
    history = lifecycle_intervention_history_view(projection)
    if history is None:
        history_reason = "single-batch no-intervention lifecycle history is unavailable"
    elif any(
        (
            history.resume_transitions,
            history.operator_pause_transitions,
            history.cancellation_transitions,
            history.manual_outbox_requeues,
        )
    ):
        history_reason = "single-batch required no lifecycle or manual outbox intervention"
    else:
        history_reason = None
    governance = governance_history_view(projection)
    recorded_input = any(
        item.answers or item.decisions for item in governance.clarifications_by_id.values()
    )
    for decisions in (
        governance.approval_decisions_by_id,
        governance.authority_decisions_by_id,
        governance.oversight_decisions_by_id,
    ):
        for decision in decisions.values():
            decider = decision.model_dump(mode="json").get("decider")
            actor_kind = (
                cast(dict[str, object], decider).get("kind") if isinstance(decider, dict) else None
            )
            if not isinstance(actor_kind, str) or actor_kind not in {
                "agent",
                "controller",
                "scheduler",
                "system",
            }:
                recorded_input = True
    if not intervention and history_reason is None and not recorded_input:
        return verdict
    reasons = [*verdict.violations]
    if intervention:
        reasons.append(
            "single-batch required the no-intervention path (current decision authority)"
        )
    if history_reason is not None:
        reasons.append(history_reason)
    if recorded_input:
        reasons.append("single-batch has recorded human or unattributed governance input")
    violations = tuple(dict.fromkeys(reasons))
    return verdict.model_copy(update={"passed": False, "violations": violations})
