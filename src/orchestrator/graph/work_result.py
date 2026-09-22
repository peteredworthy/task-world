"""Context resolution and compilation for the work-result decision family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal, cast

from pydantic import TypeAdapter, field_validator

from orchestrator.graph.decision_contracts import (
    BlockedWorkResult,
    DecisionModel,
    WORK_RESULT_SCHEMA_ID,
    WORK_RESULT_SCHEMA_VERSION,
    WorkResult,
    work_result_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    bound_decision_read_set,
    bound_input as _bound_input,
    canonical_decision_answer_hash,
    resolve_decision_applicability,
)
from orchestrator.graph.models import (
    CandidateRecord,
    CheckResultRecord,
    DecisionAnswerRecord,
    DecisionAnswerValue,
    GapClassificationRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_collections import FrozenMap
from orchestrator.graph.projection_queries import (
    input_bindings_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph.projections import GraphProjection


_DecisionModel = DecisionModel


class ResolvedWorkResultContext(_DecisionModel):
    """Exact frozen authority for one effectful worker result."""

    node_id: str
    routine_snapshot_record_id: str
    bound_inputs: tuple[DecisionBoundInput, ...]
    evidence_aliases: FrozenMap[str, str]
    task_region_id: str
    semantic_stage: Literal["effectful_batch", "corrective_work"]

    @field_validator("bound_inputs", mode="before")
    @classmethod
    def freeze_work_result_inputs(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    @field_validator("evidence_aliases", mode="before")
    @classmethod
    def freeze_work_result_evidence(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("evidence_aliases must be an object")
        return FrozenMap(cast(dict[str, str], value))

    def protected_question_context(self) -> dict[str, Any]:
        return {
            "question": "Is the implemented work ready for validation, or is it blocked?",
            "answer_family": "work_result",
            "evidence_aliases": dict(self.evidence_aliases.object_items()),
            "semantic_stage": self.semantic_stage,
            "task_region_id": self.task_region_id,
            "source_references": {
                "routine_snapshot_record_id": self.routine_snapshot_record_id,
                "bound_input_record_ids": [item.record_id for item in self.bound_inputs],
            },
        }


def compile_work_result(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Compile a worker result without granting it graph-mutation authority."""
    resolved = resolve_work_result_context(projection, node_id)
    parsed = cast(WorkResult, TypeAdapter(WorkResult).validate_python(dict(answer)))
    if isinstance(parsed, BlockedWorkResult):
        unknown_evidence = sorted(set(parsed.blocker.evidence) - set(resolved.evidence_aliases))
        if unknown_evidence:
            raise ValueError(f"blocker contains unknown evidence alias: {unknown_evidence}")
    canonical_answer = parsed.model_dump(mode="json")
    answer_hash = canonical_decision_answer_hash(canonical_answer)
    digest = hashlib.sha256(
        "\x00".join(
            (
                decision_request_id,
                node_id,
                WORK_RESULT_SCHEMA_ID,
                str(WORK_RESULT_SCHEMA_VERSION),
                str(DECISION_COMPILER_CONTRACT_VERSION),
                answer_hash,
            )
        ).encode("utf-8")
    ).hexdigest()
    patch_id = f"work-result-{digest[:24]}"
    record = DecisionAnswerRecord(
        record_id=f"decision-answer-{digest[:24]}",
        record_kind="graph_record",
        record_type="decision_answer",
        producer_node_id=node_id,
        producer_port="decision",
        port="decision",
        schema="DecisionAnswer",
        schema_version=WORK_RESULT_SCHEMA_VERSION,
        value=DecisionAnswerValue(
            interaction_contract="decision-v1",
            family="work_result",
            decision_request_id=decision_request_id,
            answer_schema_id=WORK_RESULT_SCHEMA_ID,
            answer_schema_version=WORK_RESULT_SCHEMA_VERSION,
            answer_schema_sha256=work_result_schema_sha256(),
            compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
            answer_sha256=answer_hash,
            answer=canonical_answer,
            consequence_patch_id=patch_id,
            bound_input_record_ids=[item.record_id for item in resolved.bound_inputs],
        ),
    )
    blocked = isinstance(parsed, BlockedWorkResult)
    return DecisionCompilation(
        patch_id=patch_id,
        base_graph_position=base_graph_position,
        ops=(),
        decision_record=record,
        bound_inputs=resolved.bound_inputs,
        read_set=bound_decision_read_set(projection, node_id, resolved.bound_inputs),
        disposition="blocked" if blocked else "proceed",
        completion_state="failed" if blocked else "completed",
        failure_reason=parsed.blocker.reason if blocked else None,
    )


def resolve_work_result_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedWorkResultContext:
    """Resolve the worker's exact snapshot and input authority."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "work_result":
        raise DecisionContractResolutionError("node is not a decision-v1 worker")
    node = node_payload_view(projection, node_id) or {}
    stage = node.get("semantic_stage")
    if stage not in {"effectful_batch", "corrective_work"}:
        raise DecisionContractResolutionError("worker has an unsupported semantic stage")
    bindings = input_bindings_view(projection).get(node_id, {})
    bound_inputs = [
        _bound_input(projection, node_id=node_id, port=port, record_id=record_id)
        for port, binding in sorted(bindings.items())
        for record_id in binding.record_ids
    ]
    task_region_id = node.get("task_region_id")
    if not isinstance(task_region_id, str) or not task_region_id.strip():
        raise DecisionContractResolutionError("worker result requires a task region")
    records = output_record_payloads_view(projection)
    baseline_candidate_id = node.get("base_snapshot_candidate_id")
    evidence_ids: set[str] = set()
    for item in bound_inputs:
        record = records.get(item.record_id)
        if not isinstance(
            record,
            (
                CandidateRecord,
                SemanticArtifactRecord,
                CheckResultRecord,
                VerificationReportRecord,
                GapClassificationRecord,
            ),
        ):
            continue
        # Correction evidence must concern its frozen rejected candidate.
        # Ordinary workers may cite bound verification of earlier dependencies.
        if (
            stage == "corrective_work"
            and isinstance(baseline_candidate_id, str)
            and isinstance(record, (CandidateRecord, CheckResultRecord, VerificationReportRecord))
            and record.candidate_id != baseline_candidate_id
        ):
            continue
        evidence_ids.add(item.record_id)
    return ResolvedWorkResultContext(
        node_id=node_id,
        routine_snapshot_record_id=applicability.routine_snapshot_record_id,
        bound_inputs=tuple(bound_inputs),
        evidence_aliases=FrozenMap(
            {f"e{index}": record_id for index, record_id in enumerate(sorted(evidence_ids), 1)}
        ),
        task_region_id=task_region_id,
        semantic_stage=cast(Literal["effectful_batch", "corrective_work"], stage),
    )


__all__ = [
    "ResolvedWorkResultContext",
    "compile_work_result",
    "resolve_work_result_context",
]
