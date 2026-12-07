"""Context resolution and compilation for the correction-decision family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal, cast

from pydantic import Field, StrictInt, TypeAdapter, field_validator

from orchestrator.graph.decision_contracts import (
    CORRECTION_DECISION_SCHEMA_ID,
    CORRECTION_DECISION_SCHEMA_VERSION,
    Batch,
    CorrectionDecision,
    CorrectiveWorkDecision,
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    DecisionModel,
    EscalateCorrectionDecision,
    ImplementationPlan,
    NoGapCorrectionDecision,
    PlanRevisionCorrectionDecision,
    ReplacePlanCorrectionDecision,
    correction_decision_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    apply_plan_amendment,
    bound_input as _bound_input,
    canonical_decision_answer_hash,
    plan_requirement_authority as _plan_requirement_authority,
    plan_amendment_policy,
    required_batch_commands_view,
    previous_horizon_report_for_failed_batch,
    resolve_decision_applicability,
    verification_report_directly_binds_candidate,
    validate_plan_bounds,
    validate_plan_required_commands,
    validate_required_batch_checks,
)
from orchestrator.graph.models import (
    CheckResultRecord,
    DecisionAnswerRecord,
    DecisionAnswerValue,
    GapClassificationRecord,
    GapClassificationValue,
    RequirementRecord,
    RoutineSnapshotRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.projection_queries import (
    input_bindings_view,
    input_bindings_for_node_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    output_record_payload_view,
    output_record_payloads_view,
    routine_snapshot_dynamic_feature_view,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.semantic_artifacts import semantic_artifact_content
from orchestrator.graph.task_evidence import frozen_feature_specification
from orchestrator.graph.semantic_applicability import accepted_implementation_plan_records


_DecisionModel = DecisionModel


class ResolvedCorrectionDecisionContext(_DecisionModel):
    """Exact failed-candidate evidence and accepted baseline for a gap answer."""

    phase: Literal["batch", "initial_plan", "plan_amendment"] = "batch"
    preserved_plan_record_id: str | None = None
    preserved_plan_verification_record_id: str | None = None
    horizon_verification_record_id: str | None = None
    authority_record_ids: tuple[str, ...] = ()
    initial_discovery_acceptance: tuple[str, ...] = ()
    initial_discovery_rubric: tuple[str, ...] = ()
    node_id: str
    routine_snapshot_record_id: str
    plan_record_id: str
    plan_verification_record_id: str | None
    failed_verification_record_id: str
    failure_report: VerificationReportRecord
    failure_judgment: SemanticArtifactRecord | None = None
    failed_check_record_ids: tuple[str, ...]
    task_region_id: str
    plan: ImplementationPlan
    selected_batch: Batch | None
    scope: str
    planning_horizon: StrictInt = Field(ge=1)
    remaining_horizons: StrictInt = Field(ge=1)
    maximum_batches: StrictInt = Field(ge=1)
    plan_requirement_aliases: FrozenMap[str, str]
    plan_requirement_record_ids: FrozenMap[str, str]
    plan_requirement_alias_order: tuple[str, ...]
    ordered_plan_requirement_record_ids: tuple[str, ...]
    plan_requirement_texts: tuple[str, ...]
    requirement_aliases: FrozenMap[str, str]
    requirement_record_ids: tuple[str, ...]
    evidence_aliases: FrozenMap[str, str]
    bound_inputs: tuple[DecisionBoundInput, ...]
    hidden_oracle_available: bool = False
    feature_specification: FrozenMap[str, Any] = Field(
        default_factory=lambda: FrozenMap[str, Any]()
    )
    hidden_oracle_command: str | None = None
    required_batch_commands: FrozenMap[str, str] = Field(
        default_factory=lambda: FrozenMap[str, str]()
    )

    @field_validator(
        "plan_requirement_aliases",
        "plan_requirement_record_ids",
        "requirement_aliases",
        "evidence_aliases",
        "required_batch_commands",
        mode="before",
    )
    @classmethod
    def freeze_correction_maps(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("correction context maps must be objects")
        return FrozenMap(cast(dict[str, str], value))

    @field_validator(
        "failed_check_record_ids",
        "authority_record_ids",
        "initial_discovery_acceptance",
        "initial_discovery_rubric",
        "plan_requirement_alias_order",
        "ordered_plan_requirement_record_ids",
        "plan_requirement_texts",
        "requirement_record_ids",
        "bound_inputs",
        mode="before",
    )
    @classmethod
    def freeze_correction_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    def scope_item_choices(self) -> list[dict[str, str]]:
        """Assign bounded selectors without reinterpreting accepted semantic scope."""
        return [
            {"alias": f"s{index}", "scope_item": item}
            for index, item in enumerate(
                self.selected_batch.scope if self.selected_batch else [], 1
            )
        ]

    def scope_item_aliases(self) -> tuple[str, ...]:
        return tuple(choice["alias"] for choice in self.scope_item_choices())

    def protected_question_context(self) -> dict[str, Any]:
        return {
            "question": (
                "What full corrected initial implementation plan should be independently "
                "verified, or is human escalation required?"
                if self.phase == "initial_plan"
                else "Does the bounded failed candidate need no action, corrective work, "
                "a conservative plan revision, or human escalation?"
            ),
            "answer_family": "correction_decision",
            "feature_specification": dict(self.feature_specification.object_items()),
            "correction_phase": self.phase,
            "plan": self.plan.model_dump(mode="json"),
            "revision_policy": (
                {
                    "operation": "full_initial_replacement",
                    "accepted_plan_exists": False,
                    "rejected_proposal_is_not_accepted_authority": True,
                    "all_frozen_requirement_aliases_required": list(self.plan_requirement_aliases),
                    "maximum_batches": self.maximum_batches,
                    "independent_plan_verification_required": True,
                    "effectful_work_allowed": False,
                }
                if self.phase == "initial_plan"
                else plan_amendment_policy(self, self.plan)
            ),
            "selected_discovery_obligations": {
                "acceptance": list(self.initial_discovery_acceptance),
                "rubric": list(self.initial_discovery_rubric),
            },
            "failure_evidence": {
                "verification_report": self.failure_report.model_dump(
                    mode="json", exclude_none=True
                ),
                "verification_judgment": (
                    self.failure_judgment.model_dump(mode="json", exclude_none=True)
                    if self.failure_judgment
                    else None
                ),
            },
            "scope": self.scope,
            "scope_item_choices": self.scope_item_choices(),
            "scope_selection_policy": {
                "selection_field": "scope_items_to_repair",
                "selection_rule": (
                    "Select only supplied scope-item aliases. Describe the diagnosis "
                    "and remedy in their separate fields; do not rephrase scope text "
                    "or supply paths as selectors."
                ),
                "preservation_rule": (
                    "Selecting a semantic scope item preserves its exact meaning and "
                    "constraints; a preservation requirement does not authorize modifying "
                    "the protected files it names."
                ),
                "accepted_batch_scope_requirements_and_checks_are_unchanged": True,
            },
            "task_region_id": self.task_region_id,
            "selected_batch": self.selected_batch.model_dump(mode="json")
            if self.selected_batch
            else None,
            "requirement_aliases": dict(self.requirement_aliases.object_items()),
            "requirements": [
                {"alias": alias, "text": text}
                for alias, text in zip(
                    self.plan_requirement_alias_order, self.plan_requirement_texts, strict=True
                )
            ],
            "evidence_aliases": dict(self.evidence_aliases.object_items()),
            "accepted_baseline": {
                "plan_record_id": (
                    self.plan_record_id if self.phase == "batch" else self.preserved_plan_record_id
                ),
                "rejected_plan_record_id": self.plan_record_id if self.phase != "batch" else None,
                "preserved_plan_verification_record_id": self.preserved_plan_verification_record_id,
                "plan_verification_record_id": self.plan_verification_record_id,
                "failed_verification_record_id": self.failed_verification_record_id,
                "failed_check_record_ids": list(self.failed_check_record_ids),
            },
            "planning_horizon": self.planning_horizon,
            "remaining_horizons": self.remaining_horizons,
            "maximum_batches": self.maximum_batches,
            "available_dispositions": (
                ["no_gap", "corrective_work", "plan_revision", "escalate"]
                if self.phase == "batch"
                else ["replace_plan", "escalate"]
                if self.phase == "initial_plan"
                else ["plan_revision", "escalate"]
            ),
            "check_policy": {
                "selected_batch_checks": [
                    check.model_dump(mode="json", exclude_none=True)
                    for batch in (
                        [self.selected_batch] if self.selected_batch else self.plan.batches
                    )
                    for check in batch.checks
                ],
                "hidden_oracle_available": self.hidden_oracle_available,
                "required_batch_commands": dict(self.required_batch_commands.object_items()),
                "final_dynamic_acceptance_is_runtime_owned": True,
            },
        }


def resolve_correction_decision_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedCorrectionDecisionContext:
    """Resolve one gap answer from exact failed evidence and the accepted plan."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "correction_decision":
        raise DecisionContractResolutionError("node is not a decision-v1 gap planner")
    node = node_payload_view(projection, node_id) or {}
    bindings = input_bindings_for_node_view(projection, node_id)
    records = output_record_payloads_view(projection)
    snapshot_id = applicability.routine_snapshot_record_id
    snapshot = records.get(snapshot_id)
    if not isinstance(snapshot, RoutineSnapshotRecord):
        raise DecisionContractResolutionError("correction decision snapshot is unavailable")

    bound_rows: list[tuple[str, str]] = []
    evidence_ports = {
        "verification_evidence",
        "verification_report",
        "check_result",
        "candidate",
        "file_state",
        "graph_status_summary",
    }
    candidate_bound_ports = (
        {"verification_evidence"} if "verification_evidence" in bindings else evidence_ports
    )
    for port, binding in sorted(bindings.items()):
        if port not in candidate_bound_ports:
            continue
        if len(binding.record_ids) != 1:
            raise DecisionContractResolutionError(
                f"correction evidence input {port!r} must bind one exact record"
            )
        bound_rows.append((port, binding.record_ids[0]))
    if not bound_rows:
        raise DecisionContractResolutionError("correction decision requires bound evidence")
    ordered_evidence_ids = [record_id for _port, record_id in bound_rows]
    evidence_ids = set(ordered_evidence_ids)
    for record_id in tuple(ordered_evidence_ids):
        record = records.get(record_id)
        if isinstance(record, VerificationReportRecord):
            for evaluated_id in record.evaluated_record_ids:
                if evaluated_id not in evidence_ids:
                    ordered_evidence_ids.append(evaluated_id)
                    evidence_ids.add(evaluated_id)
        if isinstance(record, CheckResultRecord):
            for related_id in [
                *record.value.evaluated_record_ids,
                *record.value.verification_report_record_ids,
            ]:
                if related_id not in evidence_ids:
                    ordered_evidence_ids.append(related_id)
                    evidence_ids.add(related_id)
    evidence_records = [
        records[record_id] for record_id in ordered_evidence_ids if record_id in records
    ]
    reports = [
        record for record in evidence_records if isinstance(record, VerificationReportRecord)
    ]
    checks = [record for record in evidence_records if isinstance(record, CheckResultRecord)]
    failed_reports = [record for record in reports if record.outcome == "failed"]
    failed_checks = [record for record in checks if record.value.status in {"failed", "timeout"}]
    if len(failed_reports) > 1:
        raise DecisionContractResolutionError("correction evidence has multiple failure anchors")
    anchor_report = failed_reports[0] if failed_reports else (reports[0] if reports else None)
    if anchor_report is None:
        raise DecisionContractResolutionError(
            "correction evidence requires one verification report"
        )
    anchor_node = node_payload_view(projection, anchor_report.producer_node_id) or {}
    if anchor_node.get("semantic_stage") == "plan_verification":
        return _resolve_plan_repair_context(
            projection,
            node_id=node_id,
            snapshot_id=snapshot_id,
            anchor_report=anchor_report,
            bound_rows=bound_rows,
            ordered_evidence_ids=ordered_evidence_ids,
        )
    scope = node.get("scope")
    if not isinstance(scope, str) or not scope:
        scope = anchor_node.get("declared_batch_id")
    if not isinstance(scope, str) or not scope:
        raise DecisionContractResolutionError("correction evidence has no declared batch scope")

    plans = accepted_implementation_plan_records(projection)
    plan_candidates = [
        record
        for record in plans.values()
        if record.value.schema_id == DECISION_PLAN_SCHEMA_ID
        and record.value.schema_version == DECISION_PLAN_SCHEMA_VERSION
    ]
    plan_binding = bindings.get("semantic_artifact")
    if plan_binding is not None and len(plan_binding.record_ids) == 1:
        bound_plan = records.get(plan_binding.record_ids[0])
        if isinstance(bound_plan, SemanticArtifactRecord) and (
            bound_plan.value.authority_status != "accepted"
            or bound_plan.value.semantic_role != "implementation_plan"
            or bound_plan.value.schema_id != DECISION_PLAN_SCHEMA_ID
            or bound_plan.value.schema_version != DECISION_PLAN_SCHEMA_VERSION
        ):
            bound_plan = None
        plan_candidates = [bound_plan] if isinstance(bound_plan, SemanticArtifactRecord) else []
    if len(plan_candidates) != 1:
        raise DecisionContractResolutionError(
            "correction decision requires one accepted baseline plan"
        )
    plan_record = plan_candidates[0]
    content = semantic_artifact_content(plan_record)
    raw_plan = thaw_json(content) if isinstance(content, FrozenMap) else content
    if not isinstance(raw_plan, dict):
        raise DecisionContractResolutionError("accepted correction baseline plan is malformed")
    try:
        plan = ImplementationPlan.model_validate(raw_plan)
    except ValueError as exc:
        raise DecisionContractResolutionError(
            "accepted correction baseline plan is invalid"
        ) from exc
    selected = next((batch for batch in plan.batches if batch.key == scope), None)
    if selected is None:
        raise DecisionContractResolutionError(
            "correction scope is outside the accepted baseline plan"
        )
    horizon = anchor_node.get("planning_horizon")
    if anchor_node.get("semantic_stage") == "final_audit":
        horizon = len(plan.batches)
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 1:
        raise DecisionContractResolutionError("correction evidence has no valid planning horizon")
    if horizon > len(plan.batches) or plan.batches[horizon - 1].key != scope:
        raise DecisionContractResolutionError("correction evidence horizon does not match scope")

    plan_verifiers = [
        record
        for record in records.values()
        if isinstance(record, VerificationReportRecord)
        and record.outcome == "passed"
        and plan_record.record_id in record.evaluated_record_ids
        and verification_report_directly_binds_candidate(
            projection,
            record,
            plan_record.record_id,
        )
        and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
        == "plan_verification"
    ]
    if len(plan_verifiers) != 1:
        raise DecisionContractResolutionError(
            "correction decision requires one plan verification directly bound to the accepted plan"
        )
    if plan_record.record_id not in plans:
        raise DecisionContractResolutionError(
            "correction baseline lacks declared plan selection authority"
        )
    plan_verifier = plan_verifiers[0]
    previous_horizon = previous_horizon_report_for_failed_batch(
        projection, anchor_report, plan, horizon
    )
    plan_aliases, plan_requirement_records = _plan_requirement_authority(plan_record, records)
    selected_aliases = {alias: plan_aliases[alias] for alias in selected.requirements}
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    budget = dynamic.get("patch_budget")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < len(plan.batches):
        raise DecisionContractResolutionError("correction plan exceeds frozen patch budget")
    actual_bound = [
        _bound_input(projection, node_id=node_id, port="routine_snapshot", record_id=snapshot_id)
    ]
    actual_bound.extend(
        _bound_input(projection, node_id=node_id, port=port, record_id=record_id)
        for port, record_id in bound_rows
    )
    evidence_aliases = {
        f"e{index}": record_id for index, record_id in enumerate(ordered_evidence_ids, 1)
    }
    return ResolvedCorrectionDecisionContext(
        node_id=node_id,
        routine_snapshot_record_id=snapshot_id,
        feature_specification=FrozenMap(frozen_feature_specification(projection, snapshot_id)),
        plan_record_id=plan_record.record_id,
        plan_verification_record_id=plan_verifier.record_id,
        horizon_verification_record_id=previous_horizon.record_id
        if previous_horizon is not None
        else None,
        authority_record_ids=(previous_horizon.record_id,) if previous_horizon is not None else (),
        failed_verification_record_id=anchor_report.record_id,
        failure_report=anchor_report,
        failure_judgment=_failure_judgment(records, anchor_report),
        failed_check_record_ids=tuple(record.record_id for record in failed_checks),
        task_region_id=str(node.get("task_region_id") or node_id),
        plan=plan,
        selected_batch=selected,
        scope=scope,
        planning_horizon=horizon,
        remaining_horizons=len(plan.batches) - horizon + 1,
        maximum_batches=budget,
        plan_requirement_aliases=FrozenMap(plan_aliases),
        plan_requirement_record_ids=FrozenMap(plan_requirement_records),
        plan_requirement_alias_order=tuple(plan_aliases),
        ordered_plan_requirement_record_ids=tuple(plan_requirement_records.values()),
        plan_requirement_texts=tuple(
            cast(RequirementRecord, records[record_id]).value.text
            for record_id in plan_requirement_records.values()
        ),
        requirement_aliases=FrozenMap(selected_aliases),
        requirement_record_ids=tuple(
            plan_requirement_records[alias] for alias in selected.requirements
        ),
        evidence_aliases=FrozenMap(evidence_aliases),
        bound_inputs=tuple(actual_bound),
        hidden_oracle_available=bool(dynamic.get("hidden_oracle_command")),
        hidden_oracle_command=(
            value
            if isinstance(value := dynamic.get("hidden_oracle_command"), str) and value
            else None
        ),
        required_batch_commands=required_batch_commands_view(projection),
    )


def _failure_judgment(
    records: Mapping[str, Any], report: VerificationReportRecord
) -> SemanticArtifactRecord | None:
    record = records.get(report.value.judgment_artifact_record_id or "")
    if (
        isinstance(record, SemanticArtifactRecord)
        and record.producer_node_id == report.producer_node_id
        and record.value.semantic_role == "verification_judgment"
    ):
        return record
    return None


def _require_unaccepted_initial_plan(projection: GraphProjection) -> None:
    """A full proposal replacement has no authority after acceptance or write work."""
    records = output_record_payloads_view(projection)
    for report in records.values():
        if not isinstance(report, VerificationReportRecord) or report.outcome != "passed":
            continue
        candidate = records.get(report.candidate_id)
        verifier = node_payload_view(projection, report.producer_node_id) or {}
        if (
            isinstance(candidate, SemanticArtifactRecord)
            and candidate.value.semantic_role == "implementation_plan"
            and verifier.get("semantic_stage") == "plan_verification"
            and verification_report_directly_binds_candidate(
                projection, report, candidate.record_id
            )
        ):
            raise DecisionContractResolutionError(
                "initial plan replacement requires no independently accepted plan"
            )
    for node_id, kind in node_kinds_view(projection).items():
        node = node_payload_view(projection, node_id) or {}
        if kind == "worker" and (
            node.get("access_mode") == "write"
            or node.get("semantic_stage") in {"effectful_batch", "corrective_work"}
        ):
            raise DecisionContractResolutionError(
                "initial plan replacement is unavailable after effectful work is authorized"
            )


def _validate_preserved_lineage(
    lineage: list[tuple[ImplementationPlan, ImplementationPlan]], horizon: int
) -> None:
    """Validate every rejected amendment against its independently verified ancestor."""
    for current_plan, prior_plan in lineage:
        if len(current_plan.batches) < len(prior_plan.batches):
            raise DecisionContractResolutionError("plan repair cannot drop prior batches")
        for index, prior_batch in enumerate(prior_plan.batches):
            current_batch = current_plan.batches[index]
            if index < horizon - 1 and current_batch != prior_batch:
                raise DecisionContractResolutionError(
                    "plan repair cannot change the accepted prefix"
                )
            if (
                current_batch.key != prior_batch.key
                or current_batch.requirements != prior_batch.requirements
                or not set(current_batch.scope).issubset(prior_batch.scope)
                or any(item not in current_batch.acceptance for item in prior_batch.acceptance)
                or any(item not in current_batch.checks for item in prior_batch.checks)
                or any(
                    item not in current_batch.review_points for item in prior_batch.review_points
                )
                or any(item not in current_batch.depends_on for item in prior_batch.depends_on)
            ):
                raise DecisionContractResolutionError(
                    "plan repair lineage weakens preserved obligations"
                )


def _resolve_plan_repair_context(
    projection: GraphProjection,
    *,
    node_id: str,
    snapshot_id: str,
    anchor_report: VerificationReportRecord,
    bound_rows: list[tuple[str, str]],
    ordered_evidence_ids: list[str],
) -> ResolvedCorrectionDecisionContext:
    """Resolve rejected proposals through their exact verification and supersession lineage."""
    records = output_record_payloads_view(projection)
    verifier_node = node_payload_view(projection, anchor_report.producer_node_id) or {}
    all_bindings = input_bindings_view(projection)
    verifier_bindings = all_bindings.get(anchor_report.producer_node_id, {})
    plan_binding = verifier_bindings.get("semantic_artifact")
    if (
        anchor_report.outcome != "failed"
        or plan_binding is None
        or len(plan_binding.record_ids) != 1
    ):
        raise DecisionContractResolutionError(
            "plan repair requires a failed exact plan verification"
        )
    rejected_id = plan_binding.record_ids[0]
    if (
        rejected_id not in anchor_report.evaluated_record_ids
        or not verification_report_directly_binds_candidate(
            projection,
            anchor_report,
            rejected_id,
        )
    ):
        raise DecisionContractResolutionError("failed plan report does not evaluate its bound plan")

    def load_plan(record_id: str) -> tuple[SemanticArtifactRecord, ImplementationPlan]:
        record = records.get(record_id)
        if (
            not isinstance(record, SemanticArtifactRecord)
            or record.value.authority_status != "accepted"
            or record.value.schema_id != DECISION_PLAN_SCHEMA_ID
            or record.value.schema_version != DECISION_PLAN_SCHEMA_VERSION
            or record.value.semantic_role != "implementation_plan"
        ):
            raise DecisionContractResolutionError("plan repair lineage contains an invalid plan")
        content = semantic_artifact_content(record)
        raw = thaw_json(content) if isinstance(content, FrozenMap) else content
        try:
            return record, ImplementationPlan.model_validate(raw)
        except ValueError as exc:
            raise DecisionContractResolutionError("plan repair content is invalid") from exc

    rejected_record, rejected_plan = load_plan(rejected_id)
    aliases, requirement_records = _plan_requirement_authority(rejected_record, records)
    horizon = verifier_node.get("planning_horizon", 1)
    if (
        not isinstance(horizon, int)
        or isinstance(horizon, bool)
        or not 1 <= horizon <= len(rejected_plan.batches)
    ):
        raise DecisionContractResolutionError("rejected plan has an invalid repair horizon")
    authority_ids = [rejected_id]
    lineage_ids: set[str] = set()
    preserved_id: str | None = None
    preserved_verification_id: str | None = None
    current_record, current_plan = rejected_record, rejected_plan
    plan_lineage: list[tuple[ImplementationPlan, ImplementationPlan]] = []
    while True:
        if current_record.record_id in lineage_ids:
            raise DecisionContractResolutionError("plan repair supersession lineage is cyclic")
        lineage_ids.add(current_record.record_id)
        authority_ids.extend(current_record.value.source_record_ids)
        passed = [
            record
            for record in records.values()
            if isinstance(record, VerificationReportRecord)
            and record.outcome == "passed"
            and current_record.record_id in record.evaluated_record_ids
            and verification_report_directly_binds_candidate(
                projection,
                record,
                current_record.record_id,
            )
            and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
            == "plan_verification"
        ]
        if len(passed) > 1 or (current_record.record_id == rejected_id and passed):
            raise DecisionContractResolutionError(
                "rejected plan has ambiguous verification authority"
            )
        if passed:
            preserved_id = current_record.record_id
            preserved_verification_id = passed[0].record_id
            authority_ids.extend([preserved_id, preserved_verification_id])
            break
        prior_id = current_record.value.supersedes_record_id
        if prior_id is None:
            break
        if prior_id not in current_record.value.source_record_ids:
            raise DecisionContractResolutionError("plan repair supersession lacks source authority")
        prior_record, prior_plan = load_plan(prior_id)
        if _plan_requirement_authority(prior_record, records) != (aliases, requirement_records):
            raise DecisionContractResolutionError(
                "plan repair cannot change frozen requirement authority"
            )
        plan_lineage.append((current_plan, prior_plan))
        authority_ids.append(prior_id)
        current_record, current_plan = prior_record, prior_plan
    if horizon > 1 and preserved_id is None:
        raise DecisionContractResolutionError("later plan repair requires a verified baseline")
    if preserved_id is not None:
        _validate_preserved_lineage(plan_lineage, horizon)
    else:
        _require_unaccepted_initial_plan(projection)
    initial_acceptance: tuple[str, ...] = ()
    initial_rubric: tuple[str, ...] = ()
    if preserved_id is None:
        initial_reports = [
            report
            for report in records.values()
            if isinstance(report, VerificationReportRecord)
            and report.outcome == "failed"
            and current_record.record_id in report.evaluated_record_ids
            and verification_report_directly_binds_candidate(
                projection, report, current_record.record_id
            )
            and (node_payload_view(projection, report.producer_node_id) or {}).get("semantic_stage")
            == "plan_verification"
        ]
        if len(initial_reports) != 1:
            raise DecisionContractResolutionError(
                "initial plan repair requires exact original discovery verification authority"
            )
        initial_report = initial_reports[0]
        initial_verifier = node_payload_view(projection, initial_report.producer_node_id) or {}
        raw_acceptance = initial_verifier.get("acceptance")
        raw_rubric = initial_verifier.get("rubric")
        if (
            not isinstance(raw_acceptance, list)
            or not raw_acceptance
            or any(
                not isinstance(item, str) or not item.strip()
                for item in cast(list[Any], raw_acceptance)
            )
            or not isinstance(raw_rubric, list)
            or any(
                not isinstance(item, str) or not item.strip()
                for item in cast(list[Any], raw_rubric)
            )
        ):
            raise DecisionContractResolutionError(
                "initial plan repair is missing original discovery obligations"
            )
        initial_acceptance = tuple(cast(list[str], raw_acceptance))
        initial_rubric = tuple(cast(list[str], raw_rubric))
        authority_ids.append(initial_report.record_id)
    horizon_verification_id: str | None = None
    if horizon > 1:
        prior_batch_key = rejected_plan.batches[horizon - 2].key
        horizon_reports: list[VerificationReportRecord] = []
        for record_id in dict.fromkeys(authority_ids):
            record = records.get(record_id)
            if not isinstance(record, VerificationReportRecord) or record.outcome != "passed":
                continue
            source = node_payload_view(projection, record.producer_node_id) or {}
            if (
                source.get("semantic_stage") in {"effectful_batch", "corrective_work"}
                and source.get("planning_horizon") == horizon - 1
                and source.get("declared_batch_id") == prior_batch_key
            ):
                horizon_reports.append(record)
        if len(horizon_reports) != 1:
            raise DecisionContractResolutionError(
                "plan repair requires exact prior horizon verification"
            )
        horizon_verification_id = horizon_reports[0].record_id
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    budget = dynamic.get("patch_budget")
    if (
        not isinstance(budget, int)
        or isinstance(budget, bool)
        or budget < len(rejected_plan.batches)
    ):
        raise DecisionContractResolutionError("rejected plan exceeds frozen patch budget")
    node = node_payload_view(projection, node_id) or {}
    actual_bound = [
        _bound_input(projection, node_id=node_id, port="routine_snapshot", record_id=snapshot_id),
        *[
            _bound_input(projection, node_id=node_id, port=port, record_id=record_id)
            for port, record_id in bound_rows
        ],
    ]
    evidence_ids = list(dict.fromkeys([*ordered_evidence_ids, *authority_ids]))
    return ResolvedCorrectionDecisionContext(
        phase="plan_amendment" if preserved_id else "initial_plan",
        preserved_plan_record_id=preserved_id,
        preserved_plan_verification_record_id=preserved_verification_id,
        horizon_verification_record_id=horizon_verification_id,
        authority_record_ids=tuple(dict.fromkeys(authority_ids)),
        initial_discovery_acceptance=initial_acceptance,
        initial_discovery_rubric=initial_rubric,
        node_id=node_id,
        routine_snapshot_record_id=snapshot_id,
        feature_specification=FrozenMap(frozen_feature_specification(projection, snapshot_id)),
        plan_record_id=rejected_id,
        plan_verification_record_id=None,
        failed_verification_record_id=anchor_report.record_id,
        failure_report=anchor_report,
        failure_judgment=_failure_judgment(records, anchor_report),
        failed_check_record_ids=(),
        task_region_id=str(node.get("task_region_id") or node_id),
        plan=rejected_plan,
        selected_batch=None,
        scope="plan",
        planning_horizon=horizon,
        remaining_horizons=len(rejected_plan.batches) - horizon + 1,
        maximum_batches=budget,
        plan_requirement_aliases=FrozenMap(aliases),
        plan_requirement_record_ids=FrozenMap(requirement_records),
        plan_requirement_alias_order=tuple(aliases),
        ordered_plan_requirement_record_ids=tuple(requirement_records.values()),
        plan_requirement_texts=tuple(
            cast(RequirementRecord, records[record_id]).value.text
            for record_id in requirement_records.values()
        ),
        requirement_aliases=FrozenMap(aliases),
        requirement_record_ids=tuple(requirement_records.values()),
        evidence_aliases=FrozenMap(
            {f"e{index}": record_id for index, record_id in enumerate(evidence_ids, 1)}
        ),
        bound_inputs=tuple(actual_bound),
        hidden_oracle_available=bool(dynamic.get("hidden_oracle_command")),
        hidden_oracle_command=(
            value
            if isinstance(value := dynamic.get("hidden_oracle_command"), str) and value
            else None
        ),
        required_batch_commands=required_batch_commands_view(projection),
    )


def _correction_gap_record(
    *,
    node_id: str,
    resolved: ResolvedCorrectionDecisionContext,
    record_id: str,
    evidence_check_record_ids: tuple[str, ...],
    classification: Literal[
        "corrective_work_required",
        "no_gap",
        "human_decision_required",
        "graph_mutation_required",
    ],
) -> GapClassificationRecord:
    return GapClassificationRecord(
        record_id=record_id,
        record_kind="output",
        record_type="classified_gap",
        producer_node_id=node_id,
        producer_port="classified_gap",
        port="classified_gap",
        schema="GapClassification",
        schema_version=1,
        provenance={
            "source": "decision-v1",
            "evaluated_record_ids": [
                resolved.failed_verification_record_id,
                *evidence_check_record_ids,
            ],
        },
        value=GapClassificationValue(
            milestone_kind=resolved.scope,
            classification=classification,
            source="decision-v1",
            task_region_id=resolved.task_region_id,
            attempt_number=1,
        ),
    )


def compile_correction_decision(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Compile a canonical gap answer into bounded topology and durable records."""
    resolved = resolve_correction_decision_context(projection, node_id)
    read_set = [
        node_id,
        *(item.record_id for item in resolved.bound_inputs),
        resolved.plan_record_id,
        *([resolved.plan_verification_record_id] if resolved.plan_verification_record_id else []),
        *resolved.authority_record_ids,
        resolved.failed_verification_record_id,
        *resolved.failed_check_record_ids,
        *resolved.ordered_plan_requirement_record_ids,
        *(resolved.evidence_aliases[alias] for alias in sorted(resolved.evidence_aliases)),
    ]
    records = output_record_payloads_view(projection)
    current_position = max(
        (records[record_id].graph_position or 0 for record_id in read_set if record_id in records),
        default=0,
    )
    if base_graph_position < current_position:
        raise ValueError("correction decision baseline is stale")
    for record_id in resolved.ordered_plan_requirement_record_ids:
        requirement = records.get(record_id)
        if not isinstance(requirement, RequirementRecord):
            raise DecisionContractResolutionError(
                f"bound requirement record {record_id!r} became unavailable"
            )
        read_set.extend(
            value
            for value in (requirement.value.id, requirement.value.version)
            if value is not None
        )
    read_set.extend(
        record.producer_node_id
        for record_id in tuple(read_set)
        if (record := records.get(record_id)) is not None and record.producer_node_id is not None
    )
    parsed = cast(
        CorrectionDecision,
        TypeAdapter(CorrectionDecision).validate_python(dict(answer)),
    )
    if resolved.phase == "initial_plan" and not isinstance(
        parsed, (ReplacePlanCorrectionDecision, EscalateCorrectionDecision)
    ):
        raise ValueError("initial plan correction permits only replace_plan or escalate")
    if resolved.phase == "plan_amendment" and not isinstance(
        parsed, (PlanRevisionCorrectionDecision, EscalateCorrectionDecision)
    ):
        raise ValueError("rejected plan correction permits only plan_revision or escalate")
    if resolved.phase != "initial_plan" and isinstance(parsed, ReplacePlanCorrectionDecision):
        raise ValueError("replace_plan is unavailable after independent plan acceptance")
    canonical_answer = parsed.model_dump(mode="json")
    answer_hash = canonical_decision_answer_hash(canonical_answer)
    digest = hashlib.sha256(
        "\x00".join((decision_request_id, node_id, answer_hash)).encode("utf-8")
    ).hexdigest()
    patch_id = f"decision-patch-{digest[:24]}"
    operation_key = f"decision-{digest[:24]}"
    evidence = cast(dict[str, str], dict(resolved.evidence_aliases.object_items()))
    selected_scope_items: tuple[str, ...] = ()
    semantic_records: tuple[SemanticArtifactRecord, ...] = ()
    if isinstance(parsed, NoGapCorrectionDecision):
        unknown = sorted(set(parsed.evidence) - set(evidence))
        if unknown:
            raise ValueError(f"no_gap contains unknown evidence alias: {unknown}")
        if resolved.failed_check_record_ids or (
            output_record_payload_view(projection, resolved.failed_verification_record_id)
            and cast(
                VerificationReportRecord,
                output_record_payloads_view(projection)[resolved.failed_verification_record_id],
            ).outcome
            == "failed"
        ):
            raise ValueError("no_gap cannot dismiss a failed mandatory check or verification")
        classification = "no_gap"
        ops: list[dict[str, Any]] = []
        completion_state: Literal["completed", "failed"] = "completed"
        failure_reason = None
    elif isinstance(parsed, CorrectiveWorkDecision):
        unknown = sorted(set(parsed.evidence) - set(evidence))
        if unknown:
            raise ValueError(f"corrective work contains unknown evidence alias: {unknown}")
        if resolved.selected_batch is None:
            raise ValueError("corrective work requires an accepted batch")
        scope_items = {
            choice["alias"]: choice["scope_item"] for choice in resolved.scope_item_choices()
        }
        unknown_scope_items = sorted(set(parsed.scope_items_to_repair) - set(scope_items))
        if unknown_scope_items:
            raise ValueError(
                f"corrective work contains unknown scope item aliases: {unknown_scope_items}"
            )
        selected_scope_items = tuple(scope_items[alias] for alias in parsed.scope_items_to_repair)
        if not set(selected_scope_items).issubset(resolved.selected_batch.scope):
            raise ValueError("corrective work scope selection exceeds the failed batch scope")
        classification = "corrective_work_required"
        ops = []
        completion_state = "completed"
        failure_reason = None
    elif isinstance(parsed, (PlanRevisionCorrectionDecision, ReplacePlanCorrectionDecision)):
        classification = "graph_mutation_required"
        ops = []
        completion_state = "completed"
        failure_reason = None
    else:
        unknown = sorted(set(parsed.blocker.evidence) - set(evidence))
        if unknown:
            raise ValueError(f"blocker contains unknown evidence alias: {unknown}")
        classification = "human_decision_required"
        ops = []
        completion_state = "failed"
        needed = "; ".join(parsed.blocker.needed_information)
        failure_reason = (
            f"gap decision escalated: {parsed.blocker.reason} Needed information: {needed}."
        )[:1000]

    leases = [
        lease
        for lease in leases_view(projection).values()
        if lease.node_id == node_id and lease.state == "active" and lease.execution_id
    ]
    gap_record_id = (
        f"classified-gap-{leases[0].execution_id}"
        if len(leases) == 1
        else f"classified-gap-{digest[:24]}"
    )
    evidence_check_record_ids = resolved.failed_check_record_ids
    if isinstance(parsed, CorrectiveWorkDecision):
        from orchestrator.graph.macros import compile_reliable_plan_correction_ops

        batch = resolved.selected_batch
        if batch is None:
            raise ValueError("corrective work requires an accepted batch")
        validate_required_batch_checks(
            batch.key,
            batch.checks,
            required_batch_commands=resolved.required_batch_commands,
            hidden_oracle_command=resolved.hidden_oracle_command,
        )
        aliases = cast(dict[str, str], dict(resolved.requirement_aliases.object_items()))
        ops = compile_reliable_plan_correction_ops(
            projection=projection,
            proposed_by_node_id=node_id,
            patch_id=patch_id,
            operation_key=operation_key,
            scope=resolved.scope,
            objective=(
                f"{batch.objective} Diagnosis: {parsed.diagnosis} "
                f"Remedy: {parsed.remedy} Selected scope items: {', '.join(selected_scope_items)}"
            ),
            acceptance=list(batch.acceptance),
            checks=[check.model_dump(mode="json", exclude_none=True) for check in batch.checks],
            rubric=list(batch.review_points) or list(batch.acceptance),
            requirement_ids=[aliases[alias] for alias in batch.requirements],
            requirement_sources=[
                cast(
                    RequirementRecord, output_record_payloads_view(projection)[record_id]
                ).producer_node_id
                for record_id in (
                    cast(dict[str, str], dict(resolved.plan_requirement_record_ids.object_items()))[
                        alias
                    ]
                    for alias in batch.requirements
                )
            ],
            requirement_bindings=tuple(
                (
                    record_id,
                    cast(
                        RequirementRecord, output_record_payloads_view(projection)[record_id]
                    ).producer_node_id,
                )
                for record_id in (
                    cast(dict[str, str], dict(resolved.plan_requirement_record_ids.object_items()))[
                        alias
                    ]
                    for alias in batch.requirements
                )
            ),
            classification_record_id=gap_record_id,
        )
        # The corrective patch can bind passing checks cited by a failed
        # verifier. The durable gap must carry those exact receipts for dispatch.
        corrective_worker = next(
            cast(dict[str, Any], op["node"])
            for op in ops
            if op.get("op") == "create_node"
            and isinstance(op.get("node"), dict)
            and cast(dict[str, Any], op["node"]).get("kind") == "worker"
            and cast(dict[str, Any], op["node"]).get("semantic_stage") == "corrective_work"
        )
        evidence_check_record_ids = tuple(
            cast(list[str], corrective_worker["evidence_check_record_ids"])
        )
    elif isinstance(parsed, (PlanRevisionCorrectionDecision, ReplacePlanCorrectionDecision)):
        if isinstance(parsed, ReplacePlanCorrectionDecision):
            _require_unaccepted_initial_plan(projection)
            prospective = parsed.plan
            validate_plan_bounds(
                prospective,
                requirement_aliases=set(resolved.plan_requirement_aliases),
                maximum_batches=resolved.maximum_batches,
                hidden_oracle_available=resolved.hidden_oracle_available,
            )
            if prospective == resolved.plan:
                raise ValueError("initial plan replacement must correct the rejected proposal")
        else:
            prospective = apply_plan_amendment(
                resolved,
                parsed.amendment,
                original=resolved.plan,
            )
        validate_plan_required_commands(
            prospective,
            required_batch_commands=resolved.required_batch_commands,
            hidden_oracle_command=resolved.hidden_oracle_command,
        )
        amendment_record_id = f"semantic-artifact-amendment-{digest[:24]}"
        plan_aliases = cast(dict[str, str], dict(resolved.plan_requirement_aliases.object_items()))
        plan_requirement_records = cast(
            dict[str, str], dict(resolved.plan_requirement_record_ids.object_items())
        )
        semantic_record = SemanticArtifactRecord.model_validate(
            {
                "record_id": amendment_record_id,
                "record_kind": "graph_record",
                "record_type": "semantic_artifact",
                "schema_version": DECISION_PLAN_SCHEMA_VERSION,
                "producer_node_id": node_id,
                "port": "semantic_artifact",
                "schema": "SemanticArtifact",
                "value": {
                    "semantic_role": "implementation_plan",
                    "schema_id": DECISION_PLAN_SCHEMA_ID,
                    "schema_version": DECISION_PLAN_SCHEMA_VERSION,
                    "content": prospective.model_dump(mode="json", exclude_none=True),
                    "provenance": {
                        "source": "controller_correction_compiler",
                        "reason": parsed.reason,
                    },
                    "source_record_ids": list(
                        dict.fromkeys(
                            [
                                resolved.plan_record_id,
                                *(
                                    [resolved.plan_verification_record_id]
                                    if resolved.plan_verification_record_id
                                    else []
                                ),
                                *resolved.authority_record_ids,
                                *resolved.ordered_plan_requirement_record_ids,
                                *resolved.failed_check_record_ids,
                                resolved.failed_verification_record_id,
                            ]
                        )
                    ),
                    "requirement_ids": [
                        plan_aliases[alias] for alias in resolved.plan_requirement_alias_order
                    ],
                    "task_region_id": node_id,
                    "validation_status": "validated",
                    "authority_status": "accepted",
                    "supersedes_record_id": resolved.plan_record_id,
                },
            }
        )
        from orchestrator.graph.macros import compile_reliable_plan_amendment_ops

        selected = prospective.batches[resolved.planning_horizon - 1]
        ops = compile_reliable_plan_amendment_ops(
            projection=projection,
            proposed_by_node_id=node_id,
            patch_id=patch_id,
            operation_key=operation_key,
            amendment_record_id=amendment_record_id,
            prospective_plan=prospective.model_dump(mode="json", exclude_none=True),
            reason=parsed.reason,
            planning_horizon=resolved.planning_horizon,
            remaining_horizons=len(prospective.batches) - resolved.planning_horizon + 1,
            requirement_ids=[
                plan_aliases[alias] for alias in resolved.plan_requirement_alias_order
            ],
            trusted_requirement_record_ids=resolved.ordered_plan_requirement_record_ids,
            successor_requirement_ids=[plan_aliases[alias] for alias in selected.requirements],
            trusted_successor_requirement_record_ids=tuple(
                plan_requirement_records[alias] for alias in selected.requirements
            ),
            horizon_verification_source_node_id=(
                cast(
                    VerificationReportRecord,
                    output_record_payloads_view(projection)[
                        resolved.horizon_verification_record_id
                        or resolved.plan_verification_record_id
                        or resolved.failed_verification_record_id
                    ],
                ).producer_node_id
            ),
            preserves_verified_plan=resolved.phase != "initial_plan",
            failed_batch_verification_record_id=(
                resolved.failed_verification_record_id if resolved.phase == "batch" else None
            ),
            initial_discovery_acceptance=list(resolved.initial_discovery_acceptance),
            initial_discovery_rubric=list(resolved.initial_discovery_rubric),
        )
        semantic_records = (semantic_record,)
    elif isinstance(parsed, EscalateCorrectionDecision):
        from orchestrator.graph.macros import compile_reliable_plan_blocker_ops

        ops = compile_reliable_plan_blocker_ops(
            projection=projection,
            proposed_by_node_id=node_id,
            gate_id=f"human-gate-{digest[:24]}",
            reason=parsed.blocker.reason,
            needed_information=list(parsed.blocker.needed_information),
            evidence_record_ids=[evidence[alias] for alias in parsed.blocker.evidence],
        )
    gap_record = _correction_gap_record(
        node_id=node_id,
        resolved=resolved,
        record_id=gap_record_id,
        classification=classification,
        evidence_check_record_ids=evidence_check_record_ids,
    )
    record = DecisionAnswerRecord(
        record_id=f"decision-answer-{digest[:24]}",
        record_kind="graph_record",
        record_type="decision_answer",
        producer_node_id=node_id,
        producer_port="decision",
        port="decision",
        schema="DecisionAnswer",
        schema_version=CORRECTION_DECISION_SCHEMA_VERSION,
        value=DecisionAnswerValue(
            interaction_contract="decision-v1",
            family="correction_decision",
            decision_request_id=decision_request_id,
            answer_schema_id=CORRECTION_DECISION_SCHEMA_ID,
            answer_schema_version=CORRECTION_DECISION_SCHEMA_VERSION,
            answer_schema_sha256=correction_decision_schema_sha256(
                resolved.phase, scope_item_aliases=resolved.scope_item_aliases()
            ),
            compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
            answer_sha256=answer_hash,
            answer=canonical_answer,
            consequence_patch_id=patch_id,
            bound_input_record_ids=[item.record_id for item in resolved.bound_inputs],
        ),
    )
    return DecisionCompilation(
        patch_id=patch_id,
        base_graph_position=base_graph_position,
        ops=tuple(ops),
        decision_record=record,
        gap_records=(gap_record,),
        semantic_records=semantic_records,
        bound_inputs=resolved.bound_inputs,
        read_set=tuple(dict.fromkeys(read_set)),
        disposition=cast(Any, parsed.disposition),
        completion_state=completion_state,
        failure_reason=failure_reason,
    )


__all__ = [
    "ResolvedCorrectionDecisionContext",
    "compile_correction_decision",
    "resolve_correction_decision_context",
]
