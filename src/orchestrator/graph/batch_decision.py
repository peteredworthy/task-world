"""Context resolution and compilation for the batch-decision family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal, cast

from pydantic import Field, StrictInt, TypeAdapter, field_validator

from orchestrator.graph.decision_contracts import (
    BATCH_DECISION_SCHEMA_ID,
    BATCH_DECISION_SCHEMA_VERSION,
    Batch,
    BatchDecision,
    DecisionModel,
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    ImplementationPlan,
    ProceedBatchDecision,
    RevisePlanBatchDecision,
    batch_decision_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    apply_plan_amendment,
    bound_input,
    bound_requirement_rows,
    canonical_decision_answer_hash,
    plan_requirement_authority,
    plan_amendment_policy,
    required_batch_commands_view,
    resolve_decision_applicability,
    validate_plan_required_commands,
    verified_amendment_rework_failure,
    verification_report_directly_binds_candidate,
)
from orchestrator.graph.models import (
    DecisionAnswerRecord,
    DecisionAnswerValue,
    GapClassificationRecord,
    GapClassificationValue,
    RequirementRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.projection_queries import (
    input_bindings_for_node_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
    routine_snapshot_dynamic_feature_view,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.semantic_artifacts import semantic_artifact_content
from orchestrator.graph.task_evidence import frozen_feature_specification


_DecisionModel = DecisionModel


class ResolvedBatchDecisionContext(_DecisionModel):
    """Exact protected facts for one successor judgment."""

    node_id: str
    routine_snapshot_record_id: str
    plan_record_id: str
    plan_verification_record_id: str
    horizon_verification_record_id: str
    accepted_plan: ImplementationPlan
    selected_batch: Batch
    requirement_aliases: FrozenMap[str, str]
    plan_requirement_aliases: FrozenMap[str, str]
    plan_requirement_record_ids: FrozenMap[str, str]
    plan_requirement_alias_order: tuple[str, ...]
    ordered_plan_requirement_record_ids: tuple[str, ...]
    evidence_aliases: FrozenMap[str, str]
    requirement_record_ids: tuple[str, ...]
    remaining_horizons: StrictInt = Field(ge=1)
    planning_horizon: StrictInt = Field(ge=1)
    maximum_batches: StrictInt = Field(ge=1)
    bound_inputs: tuple[DecisionBoundInput, ...]
    hidden_oracle_available: bool = False
    rework_failure: VerificationReportRecord | None = None
    feature_specification: FrozenMap[str, Any] = Field(
        default_factory=lambda: FrozenMap[str, Any]()
    )
    hidden_oracle_command: str | None = None
    required_batch_commands: FrozenMap[str, str] = Field(
        default_factory=lambda: FrozenMap[str, str]()
    )

    @field_validator(
        "requirement_aliases",
        "plan_requirement_aliases",
        "plan_requirement_record_ids",
        "evidence_aliases",
        "required_batch_commands",
        mode="before",
    )
    @classmethod
    def freeze_requirement_aliases(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("requirement_aliases must be an object")
        return FrozenMap(cast(dict[str, str], value))

    @field_validator(
        "requirement_record_ids",
        "plan_requirement_alias_order",
        "ordered_plan_requirement_record_ids",
        "bound_inputs",
        mode="before",
    )
    @classmethod
    def freeze_context_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    def protected_question_context(self) -> dict[str, Any]:
        return {
            "question": "How should the selected verified implementation batch proceed?",
            "answer_family": "batch_decision",
            "feature_specification": dict(self.feature_specification.object_items()),
            "selected_batch": self.selected_batch.model_dump(mode="json"),
            "plan": self.accepted_plan.model_dump(mode="json"),
            "revision_policy": plan_amendment_policy(self, self.accepted_plan),
            "requirement_aliases": dict(self.requirement_aliases.object_items()),
            "evidence_aliases": dict(self.evidence_aliases.object_items()),
            "remaining_horizons": self.remaining_horizons,
            "planning_horizon": self.planning_horizon,
            "maximum_batches": self.maximum_batches,
            "available_dispositions": ["proceed", "revise_plan", "blocked"],
            "check_policy": {
                "selected_batch_checks": [
                    check.model_dump(mode="json", exclude_none=True)
                    for check in self.selected_batch.checks
                ],
                "hidden_oracle_available": self.hidden_oracle_available,
                "required_batch_commands": dict(self.required_batch_commands.object_items()),
                "final_dynamic_acceptance_is_runtime_owned": True,
            },
            "source_references": {
                "routine_snapshot_record_id": self.routine_snapshot_record_id,
                "plan_record_id": self.plan_record_id,
                "plan_verification_record_id": self.plan_verification_record_id,
                "horizon_verification_record_id": self.horizon_verification_record_id,
                "requirement_record_ids": list(self.requirement_record_ids),
            },
        }


def resolve_batch_decision_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedBatchDecisionContext:
    """Resolve the selected batch only from exact accepted successor inputs."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "batch_decision":
        raise DecisionContractResolutionError("node is not a decision-v1 successor")
    node = node_payload_view(projection, node_id) or {}
    bindings = input_bindings_for_node_view(projection, node_id)
    horizon_verifier_binding = bindings.get("verification_report")
    plan_verifier_binding = bindings.get("plan_verification_report")
    plan_binding = bindings.get("semantic_artifact")
    if horizon_verifier_binding is None or len(horizon_verifier_binding.record_ids) != 1:
        raise DecisionContractResolutionError(
            "decision successor requires one exact horizon verification record"
        )
    if plan_binding is None or len(plan_binding.record_ids) != 1:
        raise DecisionContractResolutionError("decision successor requires one exact accepted plan")
    plan_id = plan_binding.record_ids[0]
    records = output_record_payloads_view(projection)
    plan_record = records.get(plan_id)
    if not isinstance(plan_record, SemanticArtifactRecord):
        raise DecisionContractResolutionError("bound plan is not a semantic artifact")
    if (
        plan_record.value.authority_status != "accepted"
        or plan_record.value.schema_id != DECISION_PLAN_SCHEMA_ID
        or plan_record.value.schema_version != DECISION_PLAN_SCHEMA_VERSION
        or plan_record.value.semantic_role != "implementation_plan"
    ):
        raise DecisionContractResolutionError("bound plan is not the accepted decision plan")
    content = semantic_artifact_content(plan_record)
    raw_plan = thaw_json(content) if isinstance(content, FrozenMap) else content
    if not isinstance(raw_plan, dict):
        raise DecisionContractResolutionError("bound decision plan content is malformed")
    try:
        plan = ImplementationPlan.model_validate(raw_plan)
    except ValueError as exc:
        raise DecisionContractResolutionError("bound decision plan content is invalid") from exc
    horizon = node.get("planning_horizon")
    remaining = node.get("reliable_plan_remaining_horizons")
    if (
        not isinstance(horizon, int)
        or isinstance(horizon, bool)
        or horizon < 1
        or horizon > len(plan.batches)
        or not isinstance(remaining, int)
        or isinstance(remaining, bool)
        or remaining != len(plan.batches) - horizon + 1
    ):
        raise DecisionContractResolutionError("successor horizon does not match the accepted plan")
    selected = plan.batches[horizon - 1]
    if node.get("scope") != selected.key:
        raise DecisionContractResolutionError("successor scope does not match selected plan batch")

    horizon_verifier_id = horizon_verifier_binding.record_ids[0]
    horizon_verifier = records.get(horizon_verifier_id)
    if not isinstance(horizon_verifier, VerificationReportRecord) or horizon_verifier.outcome != (
        "passed"
    ):
        raise DecisionContractResolutionError("bound horizon verifier is not passing")
    if plan_verifier_binding is None:
        if horizon != 1:
            raise DecisionContractResolutionError(
                "decision successor requires one exact independent plan verification record"
            )
        plan_verifier_id = horizon_verifier_id
        plan_verifier_port = "verification_report"
    elif len(plan_verifier_binding.record_ids) != 1:
        raise DecisionContractResolutionError(
            "decision successor requires one exact independent plan verification record"
        )
    else:
        plan_verifier_id = plan_verifier_binding.record_ids[0]
        plan_verifier_port = "plan_verification_report"
    plan_verifier = records.get(plan_verifier_id)
    plan_verifier_node = (
        node_payload_view(projection, plan_verifier.producer_node_id)
        if isinstance(plan_verifier, VerificationReportRecord)
        else None
    )
    if (
        not isinstance(plan_verifier, VerificationReportRecord)
        or plan_verifier.outcome != "passed"
        or plan_id not in plan_verifier.evaluated_record_ids
        or not verification_report_directly_binds_candidate(
            projection,
            plan_verifier,
            plan_id,
        )
        or plan_verifier_node is None
        or plan_verifier_node.get("semantic_stage") != "plan_verification"
    ):
        raise DecisionContractResolutionError(
            "bound independent plan verifier is not directly bound to the accepted plan"
        )
    if horizon == 1:
        if horizon_verifier_id != plan_verifier_id:
            raise DecisionContractResolutionError(
                "initial successor horizon must be gated by its exact plan verification"
            )
    else:
        horizon_verifier_node = (
            node_payload_view(projection, horizon_verifier.producer_node_id) or {}
        )
        prior_batch = plan.batches[horizon - 2]
        if (
            horizon_verifier_node.get("semantic_stage")
            not in {"effectful_batch", "corrective_work"}
            or horizon_verifier_node.get("planning_horizon") != horizon - 1
            or horizon_verifier_node.get("declared_batch_id") != prior_batch.key
        ):
            raise DecisionContractResolutionError(
                "successor horizon is not gated by the exact prior batch verification"
            )

    plan_aliases, plan_requirement_records = plan_requirement_authority(plan_record, records)
    unknown_selected_aliases = [
        alias for alias in selected.requirements if alias not in plan_aliases
    ]
    if unknown_selected_aliases:
        raise DecisionContractResolutionError("selected batch contains unknown requirement aliases")
    requirement_rows = bound_requirement_rows(projection, node_id)
    expected_record_ids = tuple(plan_requirement_records[alias] for alias in selected.requirements)
    if tuple(row[2] for row in requirement_rows) != expected_record_ids:
        raise DecisionContractResolutionError(
            "selected batch requirements do not match exact supplied aliases"
        )
    aliases = {alias: plan_aliases[alias] for alias in selected.requirements}
    bound = [
        bound_input(
            projection,
            node_id=node_id,
            port="routine_snapshot",
            record_id=applicability.routine_snapshot_record_id,
        ),
        bound_input(projection, node_id=node_id, port="semantic_artifact", record_id=plan_id),
        bound_input(
            projection,
            node_id=node_id,
            port="verification_report",
            record_id=horizon_verifier_id,
        ),
        *(
            [
                bound_input(
                    projection,
                    node_id=node_id,
                    port=plan_verifier_port,
                    record_id=plan_verifier_id,
                )
            ]
            if plan_verifier_port != "verification_report"
            else []
        ),
        *[
            bound_input(projection, node_id=node_id, port=port, record_id=record_id)
            for port, _record, record_id in requirement_rows
        ],
    ]
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    rework_failure = verified_amendment_rework_failure(projection, node_id)
    if node.get("recovery_of_record_id") is not None and rework_failure is None:
        raise DecisionContractResolutionError(
            "verified amendment rework lineage is invalid or still owned"
        )
    if rework_failure is not None:
        bound.append(
            bound_input(
                projection,
                node_id=node_id,
                port="verification_evidence",
                record_id=rework_failure.record_id,
            )
        )
    patch_budget = dynamic.get("patch_budget")
    if (
        not isinstance(patch_budget, int)
        or isinstance(patch_budget, bool)
        or patch_budget < 1
        or len(plan.batches) > patch_budget
    ):
        raise DecisionContractResolutionError(
            "successor plan exceeds or lacks the frozen dynamic-feature patch budget"
        )
    evidence_ids = sorted({plan_id, plan_verifier_id, horizon_verifier_id})
    return ResolvedBatchDecisionContext(
        node_id=node_id,
        routine_snapshot_record_id=applicability.routine_snapshot_record_id,
        feature_specification=FrozenMap(
            frozen_feature_specification(projection, applicability.routine_snapshot_record_id)
        ),
        plan_record_id=plan_id,
        plan_verification_record_id=plan_verifier_id,
        horizon_verification_record_id=horizon_verifier_id,
        accepted_plan=plan,
        selected_batch=selected,
        rework_failure=rework_failure,
        requirement_aliases=FrozenMap(aliases),
        plan_requirement_aliases=FrozenMap(plan_aliases),
        plan_requirement_record_ids=FrozenMap(plan_requirement_records),
        plan_requirement_alias_order=tuple(plan_aliases),
        ordered_plan_requirement_record_ids=tuple(
            plan_requirement_records[alias] for alias in plan_aliases
        ),
        evidence_aliases=FrozenMap(
            {f"e{index}": record_id for index, record_id in enumerate(evidence_ids, 1)}
        ),
        requirement_record_ids=tuple(row[2] for row in requirement_rows),
        remaining_horizons=remaining,
        planning_horizon=horizon,
        maximum_batches=patch_budget,
        bound_inputs=tuple(bound),
        hidden_oracle_available=bool(dynamic.get("hidden_oracle_command")),
        hidden_oracle_command=(
            value
            if isinstance(value := dynamic.get("hidden_oracle_command"), str) and value
            else None
        ),
        required_batch_commands=required_batch_commands_view(projection),
    )


def compile_batch_decision(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Purely derive one successor patch and canonical judgment record."""
    resolved = resolve_batch_decision_context(projection, node_id)
    parsed = cast(
        BatchDecision,
        TypeAdapter(BatchDecision).validate_python(dict(answer)),
    )
    canonical_answer = parsed.model_dump(mode="json")
    answer_hash = canonical_decision_answer_hash(canonical_answer)
    digest = hashlib.sha256(
        "\x00".join((decision_request_id, node_id, answer_hash)).encode("utf-8")
    ).hexdigest()
    patch_id = f"decision-patch-{digest[:24]}"
    operation_key = f"decision-{digest[:24]}"
    aliases = cast(dict[str, str], dict(resolved.requirement_aliases.object_items()))
    records = output_record_payloads_view(projection)
    horizon_verification = records.get(resolved.horizon_verification_record_id)
    if not isinstance(horizon_verification, VerificationReportRecord):
        raise DecisionContractResolutionError("bound horizon verification became unavailable")
    semantic_records: tuple[SemanticArtifactRecord, ...] = ()
    gap_records: tuple[GapClassificationRecord, ...] = ()
    completion_state: Literal["completed", "failed"] = "completed"
    failure_reason: str | None = None
    if isinstance(parsed, ProceedBatchDecision):
        validate_plan_required_commands(
            resolved.accepted_plan,
            required_batch_commands=resolved.required_batch_commands,
            hidden_oracle_command=resolved.hidden_oracle_command,
        )
        if resolved.rework_failure is not None:
            from orchestrator.graph.macros import compile_reliable_plan_correction_ops

            batch = resolved.selected_batch
            failure = resolved.rework_failure
            leases = [
                lease
                for lease in leases_view(projection).values()
                if lease.node_id == node_id and lease.state == "active"
            ]
            if len(leases) != 1 or leases[0].execution_id is None:
                raise DecisionContractResolutionError(
                    "amendment rework requires one active controller-owned execution"
                )
            gap_id = f"classified-gap-{leases[0].execution_id}"
            gap_records = (
                GapClassificationRecord(
                    record_id=gap_id,
                    record_kind="output",
                    record_type="classified_gap",
                    producer_node_id=node_id,
                    producer_port="classified_gap",
                    port="classified_gap",
                    schema="GapClassification",
                    schema_version=1,
                    provenance={
                        "source": "controller_verified_amendment_rework",
                        "model_answer_family": "batch_decision",
                        "model_disposition": "proceed",
                        "evaluated_record_ids": [
                            failure.record_id,
                            *failure.evaluated_record_ids,
                            resolved.plan_record_id,
                            resolved.plan_verification_record_id,
                        ],
                    },
                    value=GapClassificationValue(
                        milestone_kind=batch.key,
                        classification="corrective_work_required",
                        source="controller_verified_amendment_rework",
                        task_region_id=str(
                            (node_payload_view(projection, node_id) or {}).get("task_region_id")
                            or node_id
                        ),
                        attempt_number=1,
                    ),
                ),
            )
            plan_aliases = cast(
                dict[str, str], dict(resolved.plan_requirement_aliases.object_items())
            )
            plan_records = cast(
                dict[str, str], dict(resolved.plan_requirement_record_ids.object_items())
            )
            ops = compile_reliable_plan_correction_ops(
                projection=projection,
                proposed_by_node_id=node_id,
                patch_id=patch_id,
                operation_key=operation_key,
                scope=batch.key,
                objective=f"{batch.objective} Implementation notes: {parsed.implementation_notes}",
                acceptance=list(batch.acceptance),
                checks=[check.model_dump(mode="json", exclude_none=True) for check in batch.checks],
                rubric=list(batch.review_points) or list(batch.acceptance),
                requirement_ids=[plan_aliases[alias] for alias in batch.requirements],
                requirement_sources=[
                    cast(RequirementRecord, records[plan_records[alias]]).producer_node_id
                    for alias in batch.requirements
                ],
                requirement_bindings=tuple(
                    (
                        plan_records[alias],
                        cast(RequirementRecord, records[plan_records[alias]]).producer_node_id,
                    )
                    for alias in batch.requirements
                ),
                classification_record_id=gap_id,
            )
        else:
            batch = resolved.selected_batch
            requirement_ids = [aliases[alias] for alias in batch.requirements]
            next_batch = (
                resolved.accepted_plan.batches[resolved.planning_horizon]
                if resolved.remaining_horizons > 1
                else None
            )
            plan_aliases = cast(
                dict[str, str], dict(resolved.plan_requirement_aliases.object_items())
            )
            plan_requirement_records = cast(
                dict[str, str], dict(resolved.plan_requirement_record_ids.object_items())
            )
            from orchestrator.graph.macros import compile_reliable_plan_region_ops

            ops = compile_reliable_plan_region_ops(
                {
                    "operation_key": operation_key,
                    "scope": batch.key,
                    "objective": batch.objective,
                    "requirement_ids": requirement_ids,
                    "dependencies": list(batch.depends_on),
                    "acceptance": list(batch.acceptance),
                    "checks": [
                        item.model_dump(mode="json", exclude_none=True) for item in batch.checks
                    ],
                    "rubric": list(batch.review_points) or list(batch.acceptance),
                },
                projection=projection,
                proposed_by_node_id=node_id,
                patch_id=patch_id,
                trusted_plan_record_id=resolved.plan_record_id,
                trusted_plan_verification_record_id=resolved.plan_verification_record_id,
                trusted_requirement_record_ids=resolved.requirement_record_ids,
                implementation_notes=parsed.implementation_notes,
                next_scope=next_batch.key if next_batch is not None else None,
                next_requirement_ids=(
                    [plan_aliases[alias] for alias in next_batch.requirements]
                    if next_batch is not None
                    else None
                ),
                trusted_next_requirement_record_ids=(
                    tuple(plan_requirement_records[alias] for alias in next_batch.requirements)
                    if next_batch is not None
                    else None
                ),
            )
    elif isinstance(parsed, RevisePlanBatchDecision):
        prospective = apply_plan_amendment(
            resolved,
            parsed.amendment,
            original=resolved.accepted_plan,
        )
        validate_plan_required_commands(
            prospective,
            required_batch_commands=resolved.required_batch_commands,
            hidden_oracle_command=resolved.hidden_oracle_command,
        )
        amendment_record_id = f"semantic-artifact-amendment-{digest[:24]}"
        current_node = node_payload_view(projection, node_id) or {}
        plan_aliases = cast(dict[str, str], dict(resolved.plan_requirement_aliases.object_items()))
        plan_requirement_records = cast(
            dict[str, str], dict(resolved.plan_requirement_record_ids.object_items())
        )
        ordered_aliases = resolved.plan_requirement_alias_order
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
                        "source": "controller_decision_compiler",
                        "decision_request_id": decision_request_id,
                        "reason": parsed.reason,
                    },
                    "source_record_ids": [
                        resolved.plan_record_id,
                        resolved.plan_verification_record_id,
                        *(
                            [resolved.horizon_verification_record_id]
                            if resolved.horizon_verification_record_id
                            != resolved.plan_verification_record_id
                            else []
                        ),
                        *resolved.ordered_plan_requirement_record_ids,
                    ],
                    "requirement_ids": [plan_aliases[alias] for alias in ordered_aliases],
                    "task_region_id": str(current_node.get("task_region_id") or node_id),
                    "validation_status": "validated",
                    "authority_status": "accepted",
                    "supersedes_record_id": resolved.plan_record_id,
                },
            }
        )
        from orchestrator.graph.macros import compile_reliable_plan_amendment_ops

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
            requirement_ids=[plan_aliases[alias] for alias in ordered_aliases],
            trusted_requirement_record_ids=resolved.ordered_plan_requirement_record_ids,
            successor_requirement_ids=[
                plan_aliases[alias]
                for alias in prospective.batches[resolved.planning_horizon - 1].requirements
            ],
            trusted_successor_requirement_record_ids=tuple(
                plan_requirement_records[alias]
                for alias in prospective.batches[resolved.planning_horizon - 1].requirements
            ),
            horizon_verification_source_node_id=horizon_verification.producer_node_id,
        )
        semantic_records = (semantic_record,)
    else:
        unknown_evidence = sorted(set(parsed.blocker.evidence) - set(resolved.evidence_aliases))
        if unknown_evidence:
            raise ValueError(f"blocker contains unknown evidence alias: {unknown_evidence}")
        evidence = cast(dict[str, str], dict(resolved.evidence_aliases.object_items()))
        evidence_ids = [evidence[alias] for alias in parsed.blocker.evidence]
        from orchestrator.graph.macros import compile_reliable_plan_blocker_ops

        ops = compile_reliable_plan_blocker_ops(
            projection=projection,
            proposed_by_node_id=node_id,
            gate_id=f"human-gate-{digest[:24]}",
            reason=parsed.blocker.reason,
            needed_information=list(parsed.blocker.needed_information),
            evidence_record_ids=evidence_ids,
        )
        completion_state = "failed"
        needed = "; ".join(parsed.blocker.needed_information)
        failure_reason = (
            f"successor decision blocked: {parsed.blocker.reason} Needed information: {needed}."
        )[:1000]
    record_id = f"decision-answer-{digest[:24]}"
    record = DecisionAnswerRecord(
        record_id=record_id,
        record_kind="graph_record",
        record_type="decision_answer",
        producer_node_id=node_id,
        producer_port="decision",
        port="decision",
        schema="DecisionAnswer",
        schema_version=BATCH_DECISION_SCHEMA_VERSION,
        value=DecisionAnswerValue(
            interaction_contract="decision-v1",
            family="batch_decision",
            decision_request_id=decision_request_id,
            answer_schema_id=BATCH_DECISION_SCHEMA_ID,
            answer_schema_version=BATCH_DECISION_SCHEMA_VERSION,
            answer_schema_sha256=batch_decision_schema_sha256(),
            compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
            answer_sha256=answer_hash,
            answer=canonical_answer,
            consequence_patch_id=patch_id,
            bound_input_record_ids=[item.record_id for item in resolved.bound_inputs],
        ),
    )
    read_authority = [node_id, *(item.record_id for item in resolved.bound_inputs)]
    if resolved.rework_failure is not None:
        read_authority.extend(resolved.rework_failure.evaluated_record_ids)
        read_authority.extend(
            evidence_record.producer_node_id
            for record_id in resolved.rework_failure.evaluated_record_ids
            if (evidence_record := records.get(record_id)) is not None
            and evidence_record.producer_node_id is not None
        )
    for record_id in resolved.requirement_record_ids:
        requirement = records.get(record_id)
        if not isinstance(requirement, RequirementRecord):
            raise DecisionContractResolutionError(
                f"bound requirement record {record_id!r} became unavailable"
            )
        read_authority.extend(
            value
            for value in (requirement.value.id, requirement.value.version)
            if value is not None
        )
    for record_id in (
        resolved.routine_snapshot_record_id,
        resolved.plan_record_id,
        resolved.plan_verification_record_id,
        resolved.horizon_verification_record_id,
    ):
        bound_record = records.get(record_id)
        if bound_record is not None and bound_record.producer_node_id is not None:
            read_authority.append(bound_record.producer_node_id)
    return DecisionCompilation(
        patch_id=patch_id,
        base_graph_position=base_graph_position,
        ops=tuple(ops),
        decision_record=record,
        semantic_records=semantic_records,
        gap_records=gap_records,
        bound_inputs=resolved.bound_inputs,
        read_set=tuple(dict.fromkeys(read_authority)),
        disposition=parsed.disposition,
        completion_state=completion_state,
        failure_reason=failure_reason,
    )


__all__ = [
    "ResolvedBatchDecisionContext",
    "compile_batch_decision",
    "resolve_batch_decision_context",
]
