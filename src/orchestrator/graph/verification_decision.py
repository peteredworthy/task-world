"""Context resolution and compilation for the verification-decision family."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from pydantic import Field, StrictInt, field_validator, model_validator

from orchestrator.config import SemanticArtifactSchemaConfig
from orchestrator.graph.candidate_inspection import (
    candidate_inspection_from_file_state,
    validate_candidate_inspection_scope,
)
from orchestrator.graph.task_evidence import frozen_feature_specification
from orchestrator.graph.verification_protocol import candidate_protocol_history
from orchestrator.graph.command_bindings import check_command_invocation
from orchestrator.graph.final_audit_evidence import final_audit_check_candidate_id
from orchestrator.graph.decision_contracts import (
    Batch,
    ImplementationPlan,
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    VERIFICATION_DECISION_SCHEMA_ID,
    VERIFICATION_DECISION_SCHEMA_VERSION,
    DecisionModel,
    NonEmptyText,
    VerificationDecision,
    verification_decision_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    bound_decision_read_set,
    bound_input as _bound_input,
    bound_requirement_rows as _bound_requirement_rows,
    canonical_decision_answer_hash,
    resolve_decision_applicability,
    plan_requirement_authority,
    verification_report_directly_binds_candidate,
)
from orchestrator.graph.models import (
    CandidateRecord,
    CheckResultRecord,
    DecisionAnswerRecord,
    DecisionAnswerValue,
    FileStateRecord,
    GapClassificationRecord,
    RequirementRecord,
    RunnerBoundaryEntry,
    RoutineSnapshotRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.semantic_artifacts import semantic_artifact_content
from orchestrator.graph.semantic_applicability import accepted_implementation_plan_records
from orchestrator.graph.projection_queries import (
    check_results_view,
    edges_view,
    edge_by_id,
    evidence_closure_for_node,
    execution_attempts_view,
    lease_by_id,
    lease_grant_positions_view,
    passed_verification_results_by_record_id_view,
    verifier_verdicts_view,
    file_state_records_view,
    input_bindings_view,
    input_bindings_for_node_view,
    node_payload_view,
    output_record_payload_view,
    output_record_payloads_view,
    task_revision_feedback_view,
    task_units_view,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.verification_assessment import (
    MandatoryCheckReceipt,
    RevisionEvidenceError,
    VERIFICATION_JUDGMENT_SCHEMA_ID,
    VERIFICATION_JUDGMENT_SCHEMA_VERSION,
    VerificationJudgmentArtifact,
    VerificationObligation,
    assess_verification,
    decision_value_sha256,
    direct_verification_evidence,
    frozen_check_receipt,
    mandatory_check_ports,
    requirement_grades,
    verification_digest,
    verification_obligations,
)


_DecisionModel = DecisionModel

MAX_VERIFICATION_EVIDENCE_RECORDS = 64
MAX_VERIFICATION_BOUNDARY_PATHS = 16


def verification_judgment_declaration() -> SemanticArtifactSchemaConfig:
    """Build the generated declaration for public typed-verifier evidence."""
    return SemanticArtifactSchemaConfig(
        schema_id=VERIFICATION_JUDGMENT_SCHEMA_ID,
        version=VERIFICATION_JUDGMENT_SCHEMA_VERSION,
        semantic_role="verification_judgment",
        json_schema=VerificationJudgmentArtifact.model_json_schema(mode="validation"),
    )


class VerificationExecutionBoundary(_DecisionModel):
    """Bounded, explicitly available before/after observations for one candidate."""

    candidate_record_id: str
    availability: Literal["available", "unavailable"]
    unavailable_reason: str | None = None
    producer_execution_id: str | None = None
    baseline_snapshot_id: str | None = None
    baseline_snapshot_ref: str | None = None
    baseline_commit_sha: str | None = None
    baseline_tree_sha: str | None = None
    baseline_boundary_hash: str | None = None
    baseline_status_entry_count: StrictInt | None = None
    baseline_status_entries: tuple[RunnerBoundaryEntry, ...] = ()
    baseline_status_entries_omitted: StrictInt = Field(default=0, ge=0)
    candidate_snapshot_id: str | None = None
    candidate_snapshot_ref: str | None = None
    candidate_tree_sha: str | None = None
    candidate_status_entry_count: StrictInt | None = None
    candidate_status_entries: tuple[RunnerBoundaryEntry, ...] = ()
    candidate_status_entries_omitted: StrictInt = Field(default=0, ge=0)
    observation_scope: str = (
        "Exact immutable Git snapshots and non-cache dirty/status observations. "
        "Status entries are not a full listing of clean files or file modes, and "
        "snapshot references do not claim that their private Git refs remain retained. "
        "Runtime-owned checkout metadata may be retained in the recovery baseline and "
        "excluded from the candidate source tree; different snapshot hashes alone do not "
        "prove a source deletion. "
        "Use the accepted candidate file-state delta and exact check receipts alongside "
        "these observations; no command execution or arbitrary property is implied."
    )


class VerificationBatchAssessment(_DecisionModel):
    """Runtime-selected stage authority; original normative obligations remain intact."""

    plan_record_id: NonEmptyText
    plan_verification_record_id: NonEmptyText
    planning_horizon: StrictInt = Field(ge=1)
    assessment_scope: Literal["batch_contribution", "whole_feature"]
    selected_batch: Batch
    prior_batches: tuple[Batch, ...]
    future_batches: tuple[Batch, ...]
    requirement_record_ids: tuple[str, ...]


class VerificationPredecessorBatch(_DecisionModel):
    """Exact causal predecessor proof, distinct from current-candidate checks."""

    batch_key: str
    plan_record_id: str
    report_record_id: str
    report_position: StrictInt
    verification_passed_position: StrictInt
    candidate_record_id: str
    file_state_record_id: str
    input_bound_position: StrictInt
    current_producer_node_id: str
    current_execution_id: str
    current_lease_granted_position: StrictInt
    mandatory_check_receipts: tuple[MandatoryCheckReceipt, ...]
    check_positions: tuple[StrictInt, ...]
    report_value: dict[str, Any]
    report_outcome: Literal["passed"] = "passed"
    candidate_record_sha256: str
    file_state_record_sha256: str

    def offered_record_ids(self) -> tuple[str, ...]:
        return (self.report_record_id, *(item.record_id for item in self.mandatory_check_receipts))

    def evidence_record_ids(self) -> tuple[str, ...]:
        return (
            self.report_record_id,
            self.candidate_record_id,
            self.file_state_record_id,
            *(item.record_id for item in self.mandatory_check_receipts),
        )


class DependentCandidateLink(_DecisionModel):
    """Historical authority for one worker attempt, never a current proof alias."""

    revision: int
    revision_opened_position: int | None
    revision_source_record_ids: tuple[str, ...]
    candidate_id: str
    candidate_record_id: str
    candidate_position: int
    file_state_record_id: str
    execution_id: str
    lease_id: str
    lease_granted_position: int
    base_snapshot_id: str
    snapshot_id: str
    tree_sha: str


class FinalAuditPredecessorHandoff(_DecisionModel):
    """Observed lease and snapshot identities for an accepted final-audit lineage."""

    predecessor_candidate_record_id: str
    predecessor_file_state_record_id: str
    predecessor_verification_record_id: str
    predecessor_check_record_ids: tuple[str, ...]
    predecessor_check_positions: tuple[int, ...]
    predecessor_snapshot_id: str
    predecessor_verification_passed_position: int
    dependent_candidate_record_id: str
    dependent_lease_granted_position: int
    dependent_lease_base_snapshot_id: str
    dependent_file_state_record_id: str
    dependent_file_state_base_snapshot_id: str
    dependent_input_bound_position: int
    dependent_lineage: tuple[DependentCandidateLink, ...]


class ResolvedVerificationDecisionContext(_DecisionModel):
    """Frozen authority and ordered inputs for one typed verifier judgment."""

    node_id: str
    routine_snapshot_record_id: str
    candidate_record_ids: tuple[str, ...]
    obligation_table: tuple[VerificationObligation, ...]
    batch_assessment: VerificationBatchAssessment | None = None
    predecessor_batches: tuple[VerificationPredecessorBatch, ...] = ()
    predecessor_handoffs: tuple[FinalAuditPredecessorHandoff, ...] = ()
    mandatory_check_receipts: tuple[MandatoryCheckReceipt, ...] = ()
    execution_boundaries: tuple[VerificationExecutionBoundary, ...] = ()
    canonical_requirement_record_ids: tuple[str, ...] = ()
    candidate_inspections: tuple[dict[str, Any], ...] = ()
    feature_specification: dict[str, Any] = Field(default_factory=dict)
    protocol_history: dict[str, Any] = Field(default_factory=dict)
    unavailable_evidence: tuple[str, ...] = ()
    evidence_aliases: FrozenMap[str, str]
    bound_inputs: tuple[DecisionBoundInput, ...]
    semantic_stage: Literal[
        "plan_verification", "effectful_batch", "corrective_work", "final_audit"
    ]

    @field_validator(
        "candidate_record_ids",
        "obligation_table",
        "mandatory_check_receipts",
        "predecessor_batches",
        "predecessor_handoffs",
        "execution_boundaries",
        "canonical_requirement_record_ids",
        "candidate_inspections",
        "unavailable_evidence",
        "bound_inputs",
        mode="before",
    )
    @classmethod
    def freeze_verification_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    @field_validator("evidence_aliases", mode="before")
    @classmethod
    def freeze_verification_evidence(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("evidence_aliases must be an object")
        return FrozenMap(cast(dict[str, str], value))

    @model_validator(mode="after")
    def verifier_has_one_candidate_and_obligations(self) -> "ResolvedVerificationDecisionContext":
        if len(self.candidate_record_ids) != 1:
            raise DecisionContractResolutionError(
                "verification request must bind exactly one candidate"
            )
        if not self.obligation_table:
            raise DecisionContractResolutionError("verification request has no obligations")
        return self

    def protected_question_context(self) -> dict[str, Any]:
        return {
            "question": (
                "Does the proposed implementation plan address every bound obligation "
                "with complete, feasible and safe work and validation steps?"
                if self.semantic_stage == "plan_verification"
                else (
                    "How does the exact candidate satisfy each bound obligation as applicable "
                    "to the accepted current batch contribution, its acceptance and dependencies, "
                    "and every presently applicable normative and preservation constraint? "
                    "Distinguish the explicitly listed future-batch duties from work due now."
                    if self.batch_assessment is not None
                    else "How does the exact candidate satisfy each bound obligation?"
                )
            ),
            "answer_family": "verification_decision",
            "semantic_stage": self.semantic_stage,
            "judgment_policy": (
                {
                    "assessment_subject": "proposed_implementation_plan",
                    "implementation_results_required": False,
                    "planned_preconditions_are_not_completed_evidence": True,
                    "precondition_rule": (
                        "A clearly ordered implementation precondition, such as recording the "
                        "current worktree or output-file baseline before writing, is planned "
                        "work. Judge whether that step is sufficient and feasible; do not "
                        "require its future result to be recorded in the plan. Distinguish "
                        "such a step from a factual claim that inspection already occurred, "
                        "which requires evidence."
                    ),
                    "discovery_fact_rule": (
                        "An explicit discovery question about current facts remains a "
                        "blocking plan obligation. The plan must record its answer from "
                        "read-only discovery; promising future inspection does not "
                        "resolve that question. Do not waive selected discovery obligations."
                    ),
                    "reject_when": (
                        "Reject missing requirement coverage, unresolved discovery questions, "
                        "unsupported factual claims, unsafe or infeasible steps, weakened "
                        "constraints, or missing substantive validation. Keep every supplied "
                        "minimum grade; planned checks do not prove implementation success."
                    ),
                    "executable_check_rule": (
                        "Every task-required executable validation command must be declared "
                        "in the batch checks, with its exact invocation and arguments or "
                        "an offered binding that resolves to that exact invocation. A command "
                        "mentioned only in prose, acceptance, objective or review points is "
                        "not scheduled. Reject missing required declarations; their future "
                        "execution results are not required at this planning stage."
                    ),
                }
                if self.semantic_stage == "plan_verification"
                else {
                    "assessment_subject": (
                        "current_batch_implementation_candidate"
                        if self.batch_assessment is not None
                        and self.batch_assessment.assessment_scope == "batch_contribution"
                        else "completed_implementation_candidate"
                    ),
                    "obligation_applicability_rule": (
                        "Grade each original obligation against the accepted current batch's "
                        "contribution, scope, acceptance, required checks and dependencies, plus "
                        "all presently applicable normative and preservation constraints. "
                        "The original text and minimum grades remain authoritative. Absence "
                        "of work explicitly assigned to a future accepted batch is not by itself "
                        "a current-batch failure or evidence that that future work is complete. "
                        "Do not defer current acceptance, required checks, protected file/mode "
                        "preservation, input immutability, or safety constraints. A single batch "
                        "covering the whole feature must satisfy the whole feature. Final audit "
                        "must prove every feature obligation and exact required command."
                        if self.batch_assessment is not None
                        else "Require complete satisfaction of every bound obligation for this "
                        "whole implementation candidate, including all feature completion and "
                        "exact required command obligations. No future-batch deferral applies."
                    ),
                    "implementation_results_required": True,
                    "reject_when": (
                        "Reject an unsatisfied presently applicable obligation or failed mandatory check; "
                        "planned work and command success do not replace substantive evidence."
                        if self.batch_assessment is not None
                        else "Reject an unsatisfied obligation or failed mandatory check; "
                        "planned work and command success do not replace substantive evidence."
                    ),
                    "executable_check_rule": (
                        "Only an exact canonical command receipt establishes that invocation "
                        "ran. A plan's checks declare scheduled work; prose in acceptance, "
                        "objectives, worker summaries or reports is not execution evidence."
                    ),
                    "receipt_scope_rule": (
                        "A passed receipt proves the exact recorded invocation completed "
                        "successfully on its identified candidate snapshot. Judge properties "
                        "from the actual command predicate and independent evidence. Do not "
                        "infer execution of another command or argument variant, a prior "
                        "baseline, a repository comparison, or unrelated protocol obligations "
                        "from a broad oracle's success or a prior verifier's grade."
                    ),
                    "missing_evidence_rule": (
                        "Missing, unavailable or omitted evidence remains unavailable. "
                        "Use runtime-owned boundary observations when supplied, distinguish "
                        "their declared scope from stronger claims, and retain the required "
                        "minimum grades. Never manufacture proof or waive an obligation."
                    ),
                }
            ),
            "batch_assessment": (
                self.batch_assessment.model_dump(mode="json")
                if self.batch_assessment is not None
                else None
            ),
            "obligations": [item.model_dump(mode="json") for item in self.obligation_table],
            "mandatory_check_receipts": [
                item.model_dump(mode="json") for item in self.mandatory_check_receipts
            ],
            "predecessor_batches": [
                item.model_dump(mode="json") for item in self.predecessor_batches
            ],
            **(
                {
                    "predecessor_handoffs": [
                        item.model_dump(mode="json") for item in self.predecessor_handoffs
                    ]
                }
                if self.predecessor_handoffs
                else {}
            ),
            "execution_boundaries": [
                item.model_dump(mode="json") for item in self.execution_boundaries
            ],
            "candidate_inspections": list(self.candidate_inspections),
            "feature_specification": dict(self.feature_specification),
            "protocol_history": dict(self.protocol_history),
            "unavailable_evidence": list(self.unavailable_evidence),
            "evidence_aliases": dict(self.evidence_aliases.object_items()),
            "candidate_record_ids": list(self.candidate_record_ids),
            "source_references": {
                "routine_snapshot_record_id": self.routine_snapshot_record_id,
                "bound_input_record_ids": [item.record_id for item in self.bound_inputs],
                "canonical_requirement_record_ids": list(self.canonical_requirement_record_ids),
            },
        }


def _verification_candidate_ids(
    records: Mapping[str, object], bindings: Mapping[str, object], semantic_stage: str
) -> list[str]:
    candidate_ids: list[str] = []
    for port, raw_binding in bindings.items():
        record_ids = getattr(raw_binding, "record_ids", ())
        for record_id in record_ids:
            record = records.get(record_id)
            if port in {"candidate", "candidate_under_test", "semantic_artifact"} and isinstance(
                record, (CandidateRecord, SemanticArtifactRecord)
            ):
                candidate_ids.append(record_id)
            elif (
                semantic_stage == "final_audit"
                and port == "dynamic_feature_acceptance"
                and isinstance(record, CheckResultRecord)
            ):
                candidate_id = final_audit_check_candidate_id(record, records.get)
                if candidate_id is not None:
                    candidate_ids.append(candidate_id)
    return list(dict.fromkeys(candidate_ids))


def exact_candidate_file_state(
    projection: GraphProjection, candidate_record_id: str
) -> tuple[str, str, str]:
    candidate = output_record_payload_view(projection, candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        raise DecisionContractResolutionError(
            "mandatory runtime checks require an exact implementation candidate"
        )
    file_state_ids: list[str] = list(
        dict.fromkeys([*candidate.file_state_record_ids, *candidate.value.file_state_record_ids])
    )
    for singular_id in (candidate.file_state_record_id, candidate.value.file_state_record_id):
        if isinstance(singular_id, str) and singular_id not in file_state_ids:
            file_state_ids.append(singular_id)
    if len(file_state_ids) != 1:
        raise DecisionContractResolutionError(
            "mandatory runtime checks require the candidate's exact file-state record"
        )
    file_state = file_state_records_view(projection).get(file_state_ids[0])
    if (
        file_state is None
        or file_state.verdict != "captured"
        or file_state.compromised is True
        or file_state.candidate_id not in {None, candidate_record_id, candidate.candidate_id}
        or not file_state.snapshot_id
        or file_state.git is None
        or not file_state.git.ref
    ):
        raise DecisionContractResolutionError(
            "mandatory runtime checks require an eligible exact candidate file state"
        )
    return file_state_ids[0], file_state.snapshot_id, file_state.git.ref


def _validated_mandatory_check_receipts(
    projection: GraphProjection,
    *,
    node_id: str,
    semantic_stage: str,
    candidate_record_id: str,
) -> tuple[MandatoryCheckReceipt, ...]:
    node = node_payload_view(projection, node_id) or {}
    bindings = input_bindings_for_node_view(projection, node_id)
    records = output_record_payloads_view(projection)
    edges = edges_view(projection)
    latest = check_results_view(projection)
    receipts: list[MandatoryCheckReceipt] = []
    mandatory_ports = mandatory_check_ports(node)
    candidate_file_state: tuple[str, str, str] | None = None
    if mandatory_ports:
        candidate_file_state = exact_candidate_file_state(projection, candidate_record_id)
    for port in mandatory_ports:
        binding = bindings.get(port)
        if binding is None or len(binding.record_ids) != 1:
            raise DecisionContractResolutionError(
                f"verification request is missing mandatory check receipt for {port!r}"
            )
        record_id = binding.record_ids[0]
        record = records.get(record_id)
        if not isinstance(record, CheckResultRecord):
            raise DecisionContractResolutionError(
                f"verification mandatory input {port!r} is not a CheckResult receipt"
            )
        edge = edges.get(binding.edge_id or "")
        if (
            edge is None
            or edge.to_node_id != node_id
            or edge.to_port != port
            or edge.from_port != "check_result"
            or not edge.required
            or record.producer_node_id != edge.from_node_id
        ):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has a foreign producer"
            )
        producer = node_payload_view(projection, record.producer_node_id) or {}
        if producer.get("kind") != "check":
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} producer is not a check node"
            )
        expected_stage = "final_acceptance" if semantic_stage == "final_audit" else semantic_stage
        if producer.get("semantic_stage") != expected_stage:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has foreign phase policy"
            )
        latest_for_producer = latest.get(record.producer_node_id)
        if latest_for_producer is None or latest_for_producer.record_id != record_id:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} is stale"
            )
        cited_candidate_ids = list(
            dict.fromkeys(record.candidate_record_ids or record.value.candidate_record_ids)
        )
        expected_check_closure = evidence_closure_for_node(
            projection, record.producer_node_id, consumer="check"
        )
        expected_check_candidate_ids = list(expected_check_closure.candidate_record_ids) or [
            candidate_record_id
        ]
        candidate_matches = (
            (
                final_audit_check_candidate_id(record, records.get) == candidate_record_id
                if semantic_stage == "final_audit"
                else record.candidate_id == candidate_record_id
            )
            and record.candidate_record_id in {None, candidate_record_id}
            and (
                cited_candidate_ids
                == (
                    expected_check_candidate_ids
                    if semantic_stage == "final_audit"
                    else [candidate_record_id]
                )
            )
        )
        if not candidate_matches:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched candidate"
            )
        assert candidate_file_state is not None
        file_state_id, candidate_snapshot_id, candidate_snapshot_ref = candidate_file_state
        receipt_file_state_ids = list(
            dict.fromkeys([*record.file_state_record_ids, *record.value.file_state_record_ids])
        )
        expected_receipt_file_state_ids = (
            list(expected_check_closure.file_state_record_ids) or [file_state_id]
            if semantic_stage == "final_audit"
            else [file_state_id]
        )
        if (
            receipt_file_state_ids != expected_receipt_file_state_ids
            or file_state_id not in receipt_file_state_ids
        ):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched file-state evidence"
            )
        command = producer.get("command_definition")
        if not isinstance(command, dict):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has no executable command"
            )
        typed_command = dict(cast(dict[str, Any], command))
        invocation = check_command_invocation(typed_command)
        if invocation is None:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has no executable command"
            )
        _invocation, expected_text, expected_shell = invocation
        expected_id = str(typed_command.get("id") or record.producer_node_id)
        expected_timeout = typed_command.get("timeout_seconds", 300.0)
        if not isinstance(expected_timeout, int | float) or isinstance(expected_timeout, bool):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has invalid check timeout policy"
            )
        expected_binding = typed_command.get("command_binding") or producer.get("command_binding")
        if record.value.command_id != expected_id:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched command identity"
            )
        if record.value.command != typed_command:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched command definition"
            )
        if record.value.command_binding != expected_binding:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched command binding"
            )
        if record.value.command_text != expected_text:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched command text"
            )
        if record.value.timeout_seconds != float(expected_timeout):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched timeout"
            )
        snapshot_id = record.value.execution_snapshot_id
        snapshot_ref = record.value.execution_snapshot_ref
        if not snapshot_id or not snapshot_ref:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has incomplete snapshot evidence"
            )
        if snapshot_id != candidate_snapshot_id:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched candidate snapshot"
            )
        if snapshot_ref != candidate_snapshot_ref:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched snapshot ref"
            )
        environment = record.value.environment_policy
        if (
            environment.get("cwd") != record.value.execution_worktree_path
            or environment.get("source_worktree_path") != record.value.source_worktree_path
            or environment.get("snapshot_id") != snapshot_id
            or environment.get("env") != "inherited"
            or environment.get("shell") is not expected_shell
            or not isinstance(environment.get("dependency_provisioning"), list)
        ):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched environment policy"
            )
        raw_source = typed_command.get("source")
        expected_source = (
            raw_source
            if isinstance(raw_source, str) and raw_source.strip()
            else "node_command_definition"
        )
        if record.value.source != expected_source:
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has mismatched source policy"
            )
        if (record.value.status == "passed") != (record.value.classification == "passed"):
            raise DecisionContractResolutionError(
                f"verification mandatory receipt {record_id!r} has inconsistent completion"
            )
        receipts.append(frozen_check_receipt(record, port, candidate_record_id))
    return tuple(receipts)


def _execution_boundary_for_candidate(
    projection: GraphProjection, candidate_record_id: str
) -> VerificationExecutionBoundary:
    candidate = output_record_payload_view(projection, candidate_record_id)
    provenance = candidate.provenance if isinstance(candidate, CandidateRecord) else None
    execution_id = provenance.get("producer_execution_id") if provenance is not None else None

    def unavailable(reason: str) -> VerificationExecutionBoundary:
        return VerificationExecutionBoundary(
            candidate_record_id=candidate_record_id,
            producer_execution_id=execution_id if isinstance(execution_id, str) else None,
            availability="unavailable",
            unavailable_reason=reason,
        )

    if not isinstance(candidate, CandidateRecord) or not isinstance(execution_id, str):
        return unavailable("candidate has no canonical producer execution identity")
    producer = node_payload_view(projection, candidate.producer_node_id) or {}
    if producer.get("kind") != "worker":
        return unavailable("candidate producer is not an effectful worker")
    attempt = execution_attempts_view(projection).get(execution_id)
    if attempt is None or attempt.node_id != candidate.producer_node_id:
        return unavailable("candidate producer execution boundary is unavailable")
    if (
        provenance is None
        or provenance.get("producer_lease_id") != attempt.lease_id
        or provenance.get("producer_lease_generation") != attempt.lease_generation
        or attempt.state != "finalized"
        or attempt.completion_disposition != "finalized_accepted"
    ):
        return unavailable("candidate producer execution is not an exact accepted completion")
    file_state_id, snapshot_id, snapshot_ref = exact_candidate_file_state(
        projection, candidate_record_id
    )
    file_state = file_state_records_view(projection)[file_state_id]
    assert file_state.git is not None
    if (
        not all(
            (
                attempt.baseline_snapshot_id,
                attempt.baseline_snapshot_ref,
                attempt.baseline_commit_sha,
                attempt.baseline_tree_sha,
                attempt.baseline_boundary_hash,
            )
        )
        or attempt.staged_snapshot_id != snapshot_id
        or attempt.staged_tree_sha != file_state.git.tree_sha
    ):
        return unavailable("producer baseline or candidate snapshot relationship is unavailable")
    return VerificationExecutionBoundary(
        candidate_record_id=candidate_record_id,
        availability="available",
        producer_execution_id=execution_id,
        baseline_snapshot_id=attempt.baseline_snapshot_id,
        baseline_snapshot_ref=attempt.baseline_snapshot_ref,
        baseline_commit_sha=attempt.baseline_commit_sha,
        baseline_tree_sha=attempt.baseline_tree_sha,
        baseline_boundary_hash=attempt.baseline_boundary_hash,
        baseline_status_entry_count=len(attempt.baseline_entries),
        baseline_status_entries=attempt.baseline_entries[:MAX_VERIFICATION_BOUNDARY_PATHS],
        baseline_status_entries_omitted=max(
            0, len(attempt.baseline_entries) - MAX_VERIFICATION_BOUNDARY_PATHS
        ),
        candidate_snapshot_id=snapshot_id,
        candidate_snapshot_ref=snapshot_ref,
        candidate_tree_sha=file_state.git.tree_sha,
        candidate_status_entry_count=len(attempt.staged_boundary_entries),
        candidate_status_entries=attempt.staged_boundary_entries[:MAX_VERIFICATION_BOUNDARY_PATHS],
        candidate_status_entries_omitted=max(
            0, len(attempt.staged_boundary_entries) - MAX_VERIFICATION_BOUNDARY_PATHS
        ),
    )


def _supporting_verification_evidence(
    projection: GraphProjection,
    *,
    node_id: str,
    semantic_stage: str,
    candidate_record_id: str,
    direct_ids: list[str],
) -> tuple[list[str], tuple[str, ...]]:
    """Extend direct aliases only through canonical same-candidate citations."""
    if semantic_stage == "plan_verification":
        return direct_ids, ()
    records = output_record_payloads_view(projection)
    file_states = file_state_records_view(projection)
    file_state_id, snapshot_id, snapshot_ref = exact_candidate_file_state(
        projection, candidate_record_id
    )
    closure = evidence_closure_for_node(
        projection,
        node_id,
        consumer="final_audit" if semantic_stage == "final_audit" else "verifier",
    )
    evidence_ids = list(direct_ids)
    unavailable: list[str] = []
    report_positions = [
        record.graph_position
        for record_id in direct_ids
        if isinstance(record := records.get(record_id), VerificationReportRecord)
        and record.candidate_id == candidate_record_id
        and record.graph_position is not None
    ]
    check_positions = [
        record.graph_position
        for record_id in direct_ids
        if isinstance(record := records.get(record_id), CheckResultRecord)
        and record.candidate_id == candidate_record_id
        and record.graph_position is not None
    ]
    supporting_position_ceiling = min(report_positions or check_positions, default=0)
    for record_id in closure.evaluated_record_ids:
        if record_id in evidence_ids:
            continue
        record = records.get(record_id) or file_states.get(record_id)
        include = (
            isinstance(record, CandidateRecord)
            and record_id == candidate_record_id
            or isinstance(record, FileStateRecord)
            and record_id == file_state_id
            or isinstance(record, VerificationReportRecord)
            and record.candidate_id == candidate_record_id
        )
        if isinstance(record, CheckResultRecord):
            producer = node_payload_view(projection, record.producer_node_id) or {}
            raw_command = producer.get("command_definition")
            command = cast(dict[str, Any], raw_command) if isinstance(raw_command, dict) else None
            invocation = check_command_invocation(command) if command is not None else None
            environment = record.value.environment_policy
            include = (
                record.candidate_id == candidate_record_id
                and record.candidate_record_id in {None, candidate_record_id}
                and record.value.execution_snapshot_id == snapshot_id
                and record.value.execution_snapshot_ref == snapshot_ref
                and producer.get("kind") == "check"
                and command is not None
                and record.value.command == command
                and invocation is not None
                and record.value.command_text == invocation[1]
                and record.value.command_id == (command.get("id") or record.producer_node_id)
                and record.value.command_binding
                == (command.get("command_binding") or producer.get("command_binding"))
                and record.value.timeout_seconds == command.get("timeout_seconds", 300.0)
                and record.value.source == (command.get("source") or "node_command_definition")
                and (record.value.status == "passed") == (record.value.classification == "passed")
                and environment.get("cwd") == record.value.execution_worktree_path
                and environment.get("source_worktree_path") == record.value.source_worktree_path
                and environment.get("snapshot_id") == snapshot_id
                and environment.get("env") == "inherited"
                and environment.get("shell") is invocation[2]
                and isinstance(environment.get("dependency_provisioning"), list)
                and list(
                    dict.fromkeys(
                        record.file_state_record_ids or record.value.file_state_record_ids
                    )
                )
                == [file_state_id]
                and (latest := check_results_view(projection).get(record.producer_node_id))
                is not None
                and latest.record_id == record_id
            )
            if not include:
                unavailable.append(
                    f"{record_id}: check is not current evidence for the exact candidate snapshot"
                )
        elif record is None:
            unavailable.append(f"{record_id}: canonical evidence body is unavailable")
        if include:
            record_position = getattr(record, "graph_position", None)
            if record_position is None and isinstance(record, FileStateRecord):
                record_position = record.position
            if record_position is None or record_position > supporting_position_ceiling:
                include = False
                unavailable.append(
                    f"{record_id}: evidence is not an accepted predecessor of its citing receipt"
                )
        if include:
            evidence_ids.append(record_id)
    if len(evidence_ids) + len(unavailable) > MAX_VERIFICATION_EVIDENCE_RECORDS:
        raise DecisionContractResolutionError(
            "verification evidence exceeds its bounded record limit"
        )
    return evidence_ids, tuple(unavailable)


def _verification_batch_assessment(
    projection: GraphProjection, *, node_id: str, candidate_record_id: str, stage: str
) -> VerificationBatchAssessment | None:
    """Recover exact accepted plan authority from the candidate's causal producer."""
    if stage not in {"effectful_batch", "corrective_work"}:
        return None
    records = output_record_payloads_view(projection)
    candidate = records.get(candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        return None
    verifier = node_payload_view(projection, node_id) or {}
    worker = node_payload_view(projection, candidate.producer_node_id) or {}
    batch_id = verifier.get("declared_batch_id")
    horizon = verifier.get("planning_horizon")
    plans = accepted_implementation_plan_records(projection)
    has_decision_plan = any(
        record.value.schema_id == DECISION_PLAN_SCHEMA_ID for record in plans.values()
    )
    if (
        batch_id is None
        and horizon is None
        and worker.get("declared_batch_id") is None
        and worker.get("semantic_schema_id") != DECISION_PLAN_SCHEMA_ID
    ) or (not has_decision_plan and worker.get("semantic_schema_id") != DECISION_PLAN_SCHEMA_ID):
        # Fixed/non-plan graph verifiers retain strict whole-candidate assessment.
        return None
    if (
        not isinstance(batch_id, str)
        or not isinstance(horizon, int)
        or isinstance(horizon, bool)
        or worker.get("declared_batch_id") != batch_id
        or worker.get("planning_horizon") != horizon
        or worker.get("semantic_stage") != stage
    ):
        raise DecisionContractResolutionError("batch assessment has foreign candidate scope")
    all_bindings = input_bindings_view(projection)
    authority_node_id = candidate.producer_node_id
    ports = all_bindings.get(authority_node_id, {})
    seen: set[str] = set()
    while worker.get("semantic_stage") == "corrective_work":
        if authority_node_id in seen:
            raise DecisionContractResolutionError("batch assessment correction lineage is cyclic")
        seen.add(authority_node_id)
        gap_binding = ports.get("classified_gap")
        gap = (
            records.get(gap_binding.record_ids[0])
            if gap_binding is not None and len(gap_binding.record_ids) == 1
            else None
        )
        if not isinstance(gap, GapClassificationRecord):
            raise DecisionContractResolutionError("batch assessment lacks exact correction lineage")
        gap_ports = all_bindings.get(gap.producer_node_id, {})
        if gap_ports.get("semantic_artifact") is not None:
            ports = gap_ports
            break
        # Ordinary correction keeps the original batch authority. Only the exact
        # failed report/candidate chain can supply it, never an arbitrary plan.
        failed_binding = ports.get("verification_report")
        failed_report = (
            records.get(failed_binding.record_ids[0])
            if failed_binding is not None and len(failed_binding.record_ids) == 1
            else None
        )
        prior_candidate = (
            records.get(failed_report.candidate_id)
            if isinstance(failed_report, VerificationReportRecord)
            else None
        )
        if (
            not isinstance(failed_report, VerificationReportRecord)
            or worker.get("failed_verification_record_id") != failed_report.record_id
            or not isinstance(prior_candidate, CandidateRecord)
        ):
            raise DecisionContractResolutionError(
                "batch assessment correction predecessor is invalid"
            )
        authority_node_id = prior_candidate.producer_node_id
        worker = node_payload_view(projection, authority_node_id) or {}
        if worker.get("declared_batch_id") != batch_id or worker.get("planning_horizon") != horizon:
            raise DecisionContractResolutionError(
                "batch assessment correction predecessor is foreign"
            )
        ports = all_bindings.get(authority_node_id, {})
    plan_binding = ports.get("semantic_artifact")
    if plan_binding is None:
        raise DecisionContractResolutionError("batch assessment lacks exact accepted plan")
    if len(plan_binding.record_ids) != 1:
        raise DecisionContractResolutionError("batch assessment accepted plan is ambiguous")
    plan_id = plan_binding.record_ids[0]
    plan_record = plans.get(plan_id)
    if plan_record is None:
        raise DecisionContractResolutionError("batch assessment accepted plan is unavailable")
    if plan_record.value.schema_id != DECISION_PLAN_SCHEMA_ID:
        return None
    if plan_record.value.schema_version != DECISION_PLAN_SCHEMA_VERSION:
        raise DecisionContractResolutionError("batch assessment plan version is unsupported")
    report_binding = ports.get("plan_verification_report") or ports.get("verification_report")
    report = (
        records.get(report_binding.record_ids[0])
        if report_binding is not None and len(report_binding.record_ids) == 1
        else None
    )
    if (
        not isinstance(report, VerificationReportRecord)
        or report.outcome != "passed"
        or plan_id not in report.evaluated_record_ids
        or (node_payload_view(projection, report.producer_node_id) or {}).get("semantic_stage")
        != "plan_verification"
        or not verification_report_directly_binds_candidate(projection, report, plan_id)
    ):
        raise DecisionContractResolutionError("batch assessment lacks exact passing plan verifier")
    for successor in plans.values():
        if successor.value.supersedes_record_id != plan_id:
            continue
        if any(
            isinstance(item, VerificationReportRecord)
            and item.outcome == "passed"
            and successor.record_id in item.evaluated_record_ids
            and verification_report_directly_binds_candidate(projection, item, successor.record_id)
            for item in records.values()
        ):
            raise DecisionContractResolutionError("batch assessment accepted plan is superseded")
    content = semantic_artifact_content(plan_record)
    raw_plan = thaw_json(content) if isinstance(content, FrozenMap) else content
    try:
        plan = ImplementationPlan.model_validate(raw_plan)
    except ValueError as error:
        raise DecisionContractResolutionError("batch assessment plan is invalid") from error
    if horizon < 1 or horizon > len(plan.batches) or plan.batches[horizon - 1].key != batch_id:
        raise DecisionContractResolutionError("batch assessment scope differs from accepted plan")
    selected = plan.batches[horizon - 1]
    _aliases, requirement_records = plan_requirement_authority(plan_record, records)
    if any(alias not in requirement_records for alias in selected.requirements):
        raise DecisionContractResolutionError(
            "batch assessment plan has unknown requirement aliases"
        )
    expected_ids = tuple(requirement_records[alias] for alias in selected.requirements)
    if tuple(row[2] for row in _bound_requirement_rows(projection, node_id)) != expected_ids:
        raise DecisionContractResolutionError(
            "batch assessment requirements differ from accepted plan"
        )
    return VerificationBatchAssessment(
        plan_record_id=plan_id,
        plan_verification_record_id=report.record_id,
        planning_horizon=horizon,
        assessment_scope="whole_feature" if len(plan.batches) == 1 else "batch_contribution",
        selected_batch=selected,
        prior_batches=tuple(plan.batches[: horizon - 1]),
        future_batches=tuple(plan.batches[horizon:]),
        requirement_record_ids=expected_ids,
    )


def _predecessor_batch_evidence(
    projection: GraphProjection,
    *,
    candidate_record_id: str,
    assessment: VerificationBatchAssessment | None,
) -> tuple[tuple[VerificationPredecessorBatch, ...], tuple[str, ...]]:
    """Follow only the effectful producer's declared dependency input bindings.

    A passing prior verifier is proof of its own candidate. It is never a
    substitute for the current candidate's mandatory checks. Acceptance before
    the current execution's lease grant is stronger than baseline precedence.
    """
    if assessment is None or not assessment.selected_batch.depends_on:
        return (), ()
    records = output_record_payloads_view(projection)
    candidate = records.get(candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        return (), ("predecessor batches: current candidate is unavailable",)
    producer_id = candidate.producer_node_id
    execution_id = (candidate.provenance or {}).get("producer_execution_id")
    attempt = execution_attempts_view(projection).get(execution_id or "")
    lease_position = (
        lease_grant_positions_view(projection).get(attempt.lease_id) if attempt else None
    )
    if attempt is None or attempt.node_id != producer_id or lease_position is None:
        return (), ("predecessor batches: current execution chronology is unavailable",)
    # Correction may retain dependency authority only through the original
    # failed candidate chain, never through a guessed sibling worker.
    worker = node_payload_view(projection, producer_id) or {}
    seen: set[str] = set()
    while worker.get("semantic_stage") == "corrective_work":
        if producer_id in seen:
            return (), ("predecessor batches: correction lineage is cyclic",)
        seen.add(producer_id)
        failed_id = worker.get("failed_verification_record_id")
        failed = records.get(failed_id) if isinstance(failed_id, str) else None
        prior = (
            records.get(failed.candidate_id)
            if isinstance(failed, VerificationReportRecord)
            else None
        )
        if not isinstance(prior, CandidateRecord):
            return (), ("predecessor batches: correction lineage is unavailable",)
        producer_id = prior.producer_node_id
        worker = node_payload_view(projection, producer_id) or {}
    ports = input_bindings_for_node_view(projection, producer_id)
    bindings = [
        (port, binding)
        for port, binding in ports.items()
        if port.startswith("dependency_verification_")
    ]
    available: list[VerificationPredecessorBatch] = []
    unavailable: list[str] = []
    prior_by_key = {batch.key: index for index, batch in enumerate(assessment.prior_batches, 1)}
    for key in assessment.selected_batch.depends_on:
        reason = f"predecessor batch {key}: exact passing causal evidence is unavailable"
        matching = [
            (binding, records.get(binding.record_ids[0]))
            for _, binding in bindings
            if len(binding.record_ids) == 1
            and isinstance(report := records.get(binding.record_ids[0]), VerificationReportRecord)
            and (node_payload_view(projection, report.producer_node_id) or {}).get(
                "declared_batch_id"
            )
            == key
        ]
        if len(matching) != 1 or key not in prior_by_key:
            unavailable.append(reason)
            continue
        binding, report = matching[0]
        assert isinstance(report, VerificationReportRecord)
        passed = passed_verification_results_by_record_id_view(projection).get(report.record_id)
        verdict = verifier_verdicts_view(projection).get(report.candidate_id)
        predecessor = records.get(report.candidate_id)
        verifier = node_payload_view(projection, report.producer_node_id) or {}
        edge = edge_by_id(projection, binding.edge_id or "")
        if (
            not isinstance(predecessor, CandidateRecord)
            or report.outcome != "passed"
            or verifier.get("kind") != "verifier"
            or verifier.get("semantic_stage") not in {"effectful_batch", "corrective_work"}
            or verifier.get("planning_horizon") != prior_by_key[key]
            or edge is None
            or edge.from_node_id != report.producer_node_id
            or edge.to_node_id != producer_id
            or edge.from_port != "verification_report"
            or not edge.required
            or report.graph_position is None
            or passed is None
            or passed.node_id != report.producer_node_id
            or passed.candidate_id != report.candidate_id
            or verdict is None
            or verdict.verdict != "passed"
            or not report.graph_position < verdict.position <= binding.bound_at_position
            or not report.graph_position <= binding.bound_at_position < lease_position
            or not report.graph_position
            <= (binding.record_bound_positions or {}).get(report.record_id, -1)
            <= binding.bound_at_position
            or report.candidate_record_id != predecessor.record_id
            or report.candidate_record_ids != [predecessor.record_id]
            or _verification_candidate_ids(
                records,
                input_bindings_for_node_view(projection, report.producer_node_id),
                verifier["semantic_stage"],
            )
            != [predecessor.record_id]
        ):
            unavailable.append(reason)
            continue
        try:
            prior_assessment = _verification_batch_assessment(
                projection,
                node_id=report.producer_node_id,
                candidate_record_id=predecessor.record_id,
                stage=verifier["semantic_stage"],
            )
            file_state_id, _, _ = exact_candidate_file_state(projection, predecessor.record_id)
            receipts = _validated_mandatory_check_receipts(
                projection,
                node_id=report.producer_node_id,
                semantic_stage=verifier["semantic_stage"],
                candidate_record_id=predecessor.record_id,
            )
        except DecisionContractResolutionError:
            unavailable.append(reason)
            continue
        positions = tuple(records[item.record_id].graph_position for item in receipts)
        required_ids = {
            predecessor.record_id,
            file_state_id,
            *(item.record_id for item in receipts),
        }
        if (
            prior_assessment is None
            or prior_assessment.plan_record_id != assessment.plan_record_id
            or not receipts
            or any(item.status != "passed" for item in receipts)
            or any(position is None or position >= report.graph_position for position in positions)
            or not required_ids.issubset(report.evaluated_record_ids)
        ):
            unavailable.append(reason)
            continue
        available.append(
            VerificationPredecessorBatch(
                batch_key=key,
                plan_record_id=assessment.plan_record_id,
                report_record_id=report.record_id,
                report_position=report.graph_position,
                verification_passed_position=verdict.position,
                candidate_record_id=predecessor.record_id,
                file_state_record_id=file_state_id,
                input_bound_position=binding.bound_at_position,
                current_producer_node_id=candidate.producer_node_id,
                current_execution_id=attempt.execution_id,
                current_lease_granted_position=lease_position,
                mandatory_check_receipts=receipts,
                check_positions=cast(tuple[int, ...], positions),
                report_value=report.value.model_dump(mode="json"),
                candidate_record_sha256=decision_value_sha256(predecessor.model_dump(mode="json")),
                file_state_record_sha256=decision_value_sha256(
                    file_state_records_view(projection)[file_state_id].model_dump(mode="json")
                ),
            )
        )
    return tuple(available), tuple(unavailable)


def final_audit_predecessor_handoffs(
    projection: GraphProjection, node_id: str
) -> tuple[FinalAuditPredecessorHandoff, ...]:
    """Read only complete, validated handoffs. Admission uses the strict resolver."""
    node = node_payload_view(projection, node_id) or {}
    if node.get("semantic_stage") != "final_audit":
        return ()
    try:
        return resolve_verification_decision_context(projection, node_id).predecessor_handoffs
    except DecisionContractResolutionError:
        return ()


def dependent_candidate_lineage(
    projection: GraphProjection, candidate: CandidateRecord
) -> tuple[DependentCandidateLink, ...]:
    """Prove each original lease, immutable output and transition to the next lease."""
    worker = candidate.producer_node_id
    facts = task_units_view(projection).get(candidate.task_region_id or "")
    revisions = ()
    if facts is not None:
        unit = facts.unit
        if (
            unit.worker_node_id != worker
            or unit.status != "closed"
            or unit.accepted_candidate_id != candidate.candidate_id
            or facts.latest_candidate_record_id != candidate.record_id
            or unit.revision != len(unit.revisions) + 1
        ):
            raise DecisionContractResolutionError(
                f"handoff for {candidate.record_id!r} lacks exact task acceptance"
            )
        revisions = unit.revisions
    attempts = execution_attempts_view(projection)
    positions = lease_grant_positions_view(projection)
    states = file_state_records_view(projection)
    records = output_record_payloads_view(projection)
    candidates: dict[str, CandidateRecord] = {}
    for record in records.values():
        if (
            isinstance(record, CandidateRecord)
            and record.producer_node_id == worker
            and record.task_region_id == candidate.task_region_id
        ):
            if record.candidate_id in candidates:
                raise DecisionContractResolutionError(
                    f"ambiguous handoff candidate {record.candidate_id!r}"
                )
            candidates[record.candidate_id] = record
    identities = [revision.base_candidate_id for revision in revisions] + [candidate.candidate_id]
    chain: list[DependentCandidateLink] = []
    for index, identity in enumerate(identities):
        link = candidates.get(identity)
        if link is None or link.graph_position is None:
            raise DecisionContractResolutionError(f"missing handoff candidate {identity!r}")
        provenance = link.provenance or {}
        execution = provenance.get("producer_execution_id")
        attempt = attempts.get(execution) if isinstance(execution, str) else None
        lease = lease_by_id(projection, attempt.lease_id) if attempt else None
        granted = positions.get(attempt.lease_id) if attempt else None
        try:
            state_id, snapshot_id, snapshot_ref = exact_candidate_file_state(
                projection, link.record_id
            )
        except DecisionContractResolutionError as exc:
            raise DecisionContractResolutionError(
                f"invalid handoff file state for {link.record_id!r}: {exc}"
            ) from exc
        state = states[state_id]
        if (
            attempt is None
            or lease is None
            or granted is None
            or lease.execution_id != attempt.execution_id
            or lease.node_id != worker
            or attempt.node_id != worker
            or provenance.get("producer_lease_id") != lease.lease_id
            or provenance.get("producer_lease_generation") != lease.generation
            or lease.generation != attempt.lease_generation
            or attempt.completion_disposition != "finalized_accepted"
            or state.producer_node_id != worker
            or not state.base_snapshot_id
            or state.base_snapshot_id != lease.base_snapshot_id
            or state.base_snapshot_id != attempt.lease_base_snapshot_id
            or state.position is None
            or not granted < state.position < link.graph_position
            or snapshot_id != attempt.staged_snapshot_id
            or snapshot_ref != attempt.staged_snapshot_ref
            or state.git is None
            or state.git.commit_sha != attempt.staged_commit_sha
            or not state.git.tree_sha
            or state.git.tree_sha != attempt.staged_tree_sha
        ):
            raise DecisionContractResolutionError(
                f"invalid handoff execution or snapshot for {link.record_id!r}, {state_id!r}"
            )
        opening = revisions[index - 1] if index else None
        if opening is not None:
            prior = chain[-1]
            try:
                feedback = task_revision_feedback_view(projection, worker, revision=index + 1)
            except RevisionEvidenceError as exc:
                raise DecisionContractResolutionError(f"invalid handoff review: {exc}") from exc
            if (
                feedback is None
                or opening.revision != index + 1
                or opening.candidate_id != link.candidate_id
                or opening.base_snapshot_id != prior.snapshot_id
                or opening.base_snapshot_id != state.base_snapshot_id
                or not prior.candidate_position < opening.position < granted
                or attempt.execution_id not in feedback.current_revision_execution_ids
                or not opening.source_record_ids
            ):
                raise DecisionContractResolutionError(
                    f"broken handoff at revision {opening.revision} of {worker!r}"
                )
        chain.append(
            DependentCandidateLink(
                revision=index + 1,
                revision_opened_position=opening.position if opening else None,
                revision_source_record_ids=opening.source_record_ids if opening else (),
                candidate_id=identity,
                candidate_record_id=link.record_id,
                candidate_position=link.graph_position,
                file_state_record_id=state_id,
                lease_granted_position=granted,
                lease_id=lease.lease_id,
                execution_id=attempt.execution_id,
                base_snapshot_id=state.base_snapshot_id,
                snapshot_id=snapshot_id,
                tree_sha=state.git.tree_sha,
            )
        )
    return tuple(chain)


def _required_audit_handoffs(
    projection: GraphProjection,
    node_id: str,
    candidate_id: str,
    receipts: tuple[MandatoryCheckReceipt, ...],
) -> tuple[FinalAuditPredecessorHandoff, ...]:
    records = output_record_payloads_view(projection)
    candidate = records.get(candidate_id)
    if not isinstance(candidate, CandidateRecord):
        return ()
    worker = node_payload_view(projection, candidate.producer_node_id) or {}
    if worker.get("semantic_schema_id") != DECISION_PLAN_SCHEMA_ID:
        return ()
    receipt = next(
        (item for item in receipts if item.input_port == "dynamic_feature_acceptance"), None
    )
    final_check = records.get(receipt.record_id) if receipt else None
    if (
        receipt is None
        and receipts
        and "candidate_under_test" in input_bindings_view(projection).get(node_id, {})
    ):
        # A direct whole-candidate review can carry a final check on a numbered
        # port. Only an exact plan with no predecessors needs no handoff.
        direct = _verification_batch_assessment(
            projection,
            node_id=node_id,
            candidate_record_id=candidate_id,
            stage=str(worker.get("semantic_stage")),
        )
        if direct and not direct.selected_batch.depends_on:
            return ()
    if not isinstance(final_check, CheckResultRecord) or final_check.graph_position is None:
        raise DecisionContractResolutionError(f"missing final check for handoff {candidate_id!r}")

    assessment = _final_audit_batch_assessment(projection, records, final_check, candidate_id)
    if assessment is None:
        raise DecisionContractResolutionError(
            f"missing exact batch review for handoff {candidate_id!r}"
        )
    if not assessment.selected_batch.depends_on:
        return ()
    predecessors, unavailable = _predecessor_batch_evidence(
        projection, candidate_record_id=candidate_id, assessment=assessment
    )
    if unavailable or len(predecessors) != len(assessment.selected_batch.depends_on):
        raise DecisionContractResolutionError(
            f"incomplete handoff for {candidate_id!r}: {', '.join(unavailable)}"
        )
    chain = dependent_candidate_lineage(projection, candidate)
    file_states = file_state_records_view(projection)
    cited = set(final_check.evaluated_record_ids)
    handoffs: list[FinalAuditPredecessorHandoff] = []
    for predecessor in predecessors:
        prior_state = file_states[predecessor.file_state_record_id]
        if (
            prior_state.snapshot_id is None
            or prior_state.snapshot_id != chain[0].base_snapshot_id
            or predecessor.input_bound_position >= chain[0].lease_granted_position
            or not set(predecessor.evidence_record_ids()) <= cited
            or predecessor.report_record_id not in final_check.verification_report_record_ids
            or predecessor.file_state_record_id not in final_check.file_state_record_ids
            or predecessor.candidate_record_id not in final_check.candidate_record_ids
        ):
            raise DecisionContractResolutionError(
                f"invalid handoff from {predecessor.candidate_record_id!r} to {candidate_id!r}"
            )
        handoffs.append(
            FinalAuditPredecessorHandoff(
                predecessor_candidate_record_id=predecessor.candidate_record_id,
                predecessor_file_state_record_id=predecessor.file_state_record_id,
                predecessor_verification_record_id=predecessor.report_record_id,
                predecessor_check_record_ids=tuple(
                    item.record_id for item in predecessor.mandatory_check_receipts
                ),
                predecessor_check_positions=predecessor.check_positions,
                predecessor_snapshot_id=prior_state.snapshot_id,
                predecessor_verification_passed_position=predecessor.verification_passed_position,
                dependent_candidate_record_id=candidate_id,
                dependent_lease_granted_position=predecessor.current_lease_granted_position,
                dependent_lease_base_snapshot_id=chain[-1].base_snapshot_id,
                dependent_file_state_record_id=chain[-1].file_state_record_id,
                dependent_file_state_base_snapshot_id=chain[-1].base_snapshot_id,
                dependent_input_bound_position=predecessor.input_bound_position,
                dependent_lineage=chain,
            )
        )
    return tuple(handoffs)


def _final_audit_batch_assessment(
    projection: GraphProjection,
    records: Mapping[str, object],
    final_check: CheckResultRecord,
    candidate_id: str,
) -> VerificationBatchAssessment | None:
    """Find the accepted effectful review of the exact final candidate."""
    if final_check.graph_position is None:
        return None
    passed = passed_verification_results_by_record_id_view(projection)
    cited = set(final_check.evaluated_record_ids)
    matches: list[tuple[str, str]] = []
    for record_id in final_check.verification_report_record_ids:
        report = records.get(record_id)
        result = passed.get(record_id)
        if (
            not isinstance(report, VerificationReportRecord)
            or record_id not in cited
            or report.outcome != "passed"
            or report.candidate_id != candidate_id
            or report.candidate_record_id != candidate_id
            or report.candidate_record_ids != [candidate_id]
            or report.graph_position is None
            or report.graph_position >= final_check.graph_position
            or result is None
            or result.node_id != report.producer_node_id
            or result.candidate_id != candidate_id
        ):
            continue
        verifier = node_payload_view(projection, report.producer_node_id) or {}
        stage = verifier.get("semantic_stage")
        if stage not in {"effectful_batch", "corrective_work"}:
            continue
        if _verification_candidate_ids(
            records, input_bindings_for_node_view(projection, report.producer_node_id), stage
        ) == [candidate_id]:
            matches.append((report.producer_node_id, stage))
    if len(matches) != 1:
        return None
    node_id, stage = matches[0]
    try:
        return _verification_batch_assessment(
            projection, node_id=node_id, candidate_record_id=candidate_id, stage=stage
        )
    except DecisionContractResolutionError:
        return None


def resolve_verification_decision_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedVerificationDecisionContext:
    """Resolve verifier obligations and evidence from exact graph bindings."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "verification_decision":
        raise DecisionContractResolutionError("node is not a decision-v1 verifier")
    node = node_payload_view(projection, node_id) or {}
    stage = node.get("semantic_stage")
    if stage not in {"plan_verification", "effectful_batch", "corrective_work", "final_audit"}:
        raise DecisionContractResolutionError("verifier has an unsupported semantic stage")
    bindings = input_bindings_for_node_view(projection, node_id)
    records = output_record_payloads_view(projection)
    bound_inputs: list[DecisionBoundInput] = []
    for port, binding in sorted(bindings.items()):
        for record_id in binding.record_ids:
            record = records.get(record_id)
            if record is None:
                raise DecisionContractResolutionError(
                    f"verification input {port!r} references missing record {record_id!r}"
                )
            bound_inputs.append(
                _bound_input(projection, node_id=node_id, port=port, record_id=record_id)
            )
    candidate_ids = _verification_candidate_ids(records, bindings, stage)
    if not candidate_ids:
        raise DecisionContractResolutionError("verification request requires a bound candidate")
    if len(candidate_ids) != 1:
        raise DecisionContractResolutionError(
            "verification request must bind exactly one candidate"
        )
    receipts = _validated_mandatory_check_receipts(
        projection,
        node_id=node_id,
        semantic_stage=stage,
        candidate_record_id=candidate_ids[0],
    )
    requirements = _bound_requirement_rows(projection, node_id)
    try:
        obligations = verification_obligations(
            node_id, node, (requirement for _, requirement, _ in requirements)
        )
    except ValueError as exc:
        raise DecisionContractResolutionError(str(exc)) from exc
    evidence_ids = direct_verification_evidence(
        (item.record_id for item in bound_inputs), records.get
    )
    evidence_ids, unavailable_evidence = _supporting_verification_evidence(
        projection,
        node_id=node_id,
        semantic_stage=stage,
        candidate_record_id=candidate_ids[0],
        direct_ids=evidence_ids,
    )
    batch_assessment = _verification_batch_assessment(
        projection, node_id=node_id, candidate_record_id=candidate_ids[0], stage=stage
    )
    predecessors, predecessor_unavailable = _predecessor_batch_evidence(
        projection, candidate_record_id=candidate_ids[0], assessment=batch_assessment
    )
    evidence_ids = list(
        dict.fromkeys(
            [
                *evidence_ids,
                *(record_id for item in predecessors for record_id in item.offered_record_ids()),
            ]
        )
    )
    unavailable_evidence = (*unavailable_evidence, *predecessor_unavailable)
    if len(evidence_ids) + len(unavailable_evidence) > MAX_VERIFICATION_EVIDENCE_RECORDS:
        raise DecisionContractResolutionError(
            "verification evidence exceeds its bounded record limit"
        )
    evidence_aliases = FrozenMap(
        {f"e{index}": record_id for index, record_id in enumerate(evidence_ids, 1)}
    )
    canonical_requirement_record_ids = tuple(
        record_id
        for record_id in evidence_closure_for_node(
            projection,
            node_id,
            consumer="final_audit" if stage == "final_audit" else "verifier",
        ).evaluated_record_ids
        if isinstance(records.get(record_id), RequirementRecord)
    )
    snapshot = records.get(applicability.routine_snapshot_record_id)
    if not isinstance(snapshot, RoutineSnapshotRecord):
        raise DecisionContractResolutionError("verification snapshot is unavailable")
    return ResolvedVerificationDecisionContext(
        node_id=node_id,
        routine_snapshot_record_id=applicability.routine_snapshot_record_id,
        candidate_record_ids=tuple(candidate_ids),
        obligation_table=obligations,
        batch_assessment=batch_assessment,
        predecessor_batches=predecessors,
        predecessor_handoffs=(
            _required_audit_handoffs(projection, node_id, candidate_ids[0], receipts)
            if stage == "final_audit"
            else ()
        ),
        mandatory_check_receipts=receipts,
        execution_boundaries=(
            (_execution_boundary_for_candidate(projection, candidate_ids[0]),)
            if stage != "plan_verification"
            else ()
        ),
        unavailable_evidence=unavailable_evidence,
        canonical_requirement_record_ids=canonical_requirement_record_ids,
        feature_specification=frozen_feature_specification(
            projection, applicability.routine_snapshot_record_id
        ),
        protocol_history=candidate_protocol_history(projection, candidate_ids[0])
        if stage != "plan_verification"
        else {"availability": "not_applicable", "reason": "proposed_plan_not_effectful_candidate"},
        candidate_inspections=candidate_inspections_for_verifier(projection, candidate_ids[0])
        if stage != "plan_verification"
        else (),
        evidence_aliases=evidence_aliases,
        bound_inputs=tuple(bound_inputs),
        semantic_stage=stage,
    )


def candidate_inspections_for_verifier(
    projection: GraphProjection, candidate_record_id: str
) -> tuple[dict[str, Any], ...]:
    file_state_id, _snapshot_id, _snapshot_ref = exact_candidate_file_state(
        projection, candidate_record_id
    )
    file_state = file_state_records_view(projection)[file_state_id]
    try:
        inspection = candidate_inspection_from_file_state(file_state)
    except ValueError as error:
        raise DecisionContractResolutionError(str(error)) from error
    if inspection is None:
        return (
            {
                "candidate_record_id": candidate_record_id,
                "file_state_record_id": file_state_id,
                "availability": "unavailable",
                "unavailable_reason": "canonical_candidate_inspection_not_recorded",
                "entries": [],
            },
        )
    if inspection.coverage == "classified_staged_source_paths_only":
        attempt = next(
            (
                attempt
                for execution_id, attempt in execution_attempts_view(projection).items()
                if file_state_id == f"file-state-{execution_id}"
                and attempt.node_id == file_state.producer_node_id
                and attempt.staged_snapshot_id == inspection.snapshot_id
                and attempt.staged_snapshot_ref == inspection.snapshot_ref
                and attempt.staged_commit_sha == inspection.commit_sha
                and attempt.staged_tree_sha == inspection.tree_sha
            ),
            None,
        )
        if attempt is None:
            raise DecisionContractResolutionError(
                "candidate inspection has no matching witnessed staged authority"
            )
        try:
            validate_candidate_inspection_scope(inspection, attempt.staged_boundary_entries)
        except ValueError as error:
            raise DecisionContractResolutionError(str(error)) from error
    candidate = output_record_payload_view(projection, candidate_record_id)
    checks = [
        {"record_id": record.record_id, "graph_position": record.graph_position}
        for record in sorted(
            (
                record
                for record in output_record_payloads_view(projection).values()
                if isinstance(record, CheckResultRecord)
                and record.candidate_id == candidate_record_id
                and record.value.execution_snapshot_id == file_state.snapshot_id
            ),
            # FrozenMap iteration is hash-dependent. These observations become
            # sealed question context, so use canonical acceptance order while
            # retaining unavailable positions as None rather than inventing one.
            key=lambda record: (
                record.graph_position is None,
                record.graph_position if record.graph_position is not None else 0,
                record.record_id,
            ),
        )
    ]
    return (
        {
            "candidate_record_id": candidate_record_id,
            **inspection.model_dump(mode="json"),
            "file_state_accepted_position": file_state.position,
            "candidate_accepted_position": candidate.graph_position
            if isinstance(candidate, CandidateRecord)
            else None,
            "check_receipt_positions": checks,
            "timing_scope": "Git observations were captured before file-state acceptance; compare canonical positions to establish their order relative to checks. They are not an earlier independent LLM judgment.",
            "facts_scope": "Git tree modes establish file kind and executable bits, not every live POSIX permission bit. Blob bytes and UTF-8 facts cover only the classified source paths listed here in this exact candidate tree. Staged source scope may include unchanged prior outputs; it is separate from this execution's FileState.paths delta and never a full clean-repository inventory.",
        },
    )


def verification_decision_citations(
    projection: GraphProjection,
    node_id: str,
    *,
    resolved: ResolvedVerificationDecisionContext | None = None,
) -> dict[str, list[str]]:
    """Share typed verifier read-set authority between compiler and callbacks.

    Requirements are normative inputs even when reached through a prior
    report rather than offered as proof aliases. Proof-body filtering cannot
    discard those identities, and callback validation must apply the same
    candidate/evidence policy as compilation.
    """
    context = resolved or resolve_verification_decision_context(projection, node_id)
    closure = evidence_closure_for_node(
        projection,
        node_id,
        consumer="final_audit" if context.semantic_stage == "final_audit" else "verifier",
    )
    authority_ids = {
        *cast(dict[str, str], dict(context.evidence_aliases.object_items())).values(),
        *context.canonical_requirement_record_ids,
    }
    citations = closure.citations()
    citations["evaluated_record_ids"] = [
        record_id for record_id in closure.evaluated_record_ids if record_id in authority_ids
    ]
    citations["evaluated_record_ids"] = list(
        dict.fromkeys(
            [
                *citations["evaluated_record_ids"],
                *(
                    record_id
                    for item in context.predecessor_batches
                    for record_id in item.evidence_record_ids()
                ),
            ]
        )
    )
    return citations


def compile_verification_decision(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Compile one exact typed verifier answer into its canonical report."""
    resolved = resolve_verification_decision_context(projection, node_id)
    parsed = VerificationDecision.model_validate(dict(answer))
    findings = tuple(parsed.findings)
    evidence = cast(dict[str, str], dict(resolved.evidence_aliases.object_items()))
    result = assess_verification(
        resolved.obligation_table, findings, resolved.mandatory_check_receipts, evidence
    )
    predecessor_evidence_ids = {
        record_id
        for item in resolved.predecessor_batches
        for record_id in item.evidence_record_ids()
    }
    for finding in parsed.findings:
        for alias in finding.evidence:
            record = output_record_payload_view(
                projection, evidence[alias]
            ) or file_state_records_view(projection).get(evidence[alias])
            candidate_id = getattr(record, "candidate_id", None)
            prior_batch_report = resolved.semantic_stage == "final_audit" and isinstance(
                record, VerificationReportRecord
            )
            if (
                candidate_id is not None
                and candidate_id not in resolved.candidate_record_ids
                and not prior_batch_report
                and evidence[alias] not in predecessor_evidence_ids
            ):
                raise ValueError("verification evidence cites a different candidate")
    outcome = result.outcome
    records = output_record_payloads_view(projection)
    report_grades = requirement_grades(resolved.obligation_table, findings, records.get)
    canonical_answer = parsed.model_dump(mode="json")
    answer_hash = canonical_decision_answer_hash(canonical_answer)
    digest = verification_digest(decision_request_id, node_id, answer_hash)
    patch_id = f"decision-patch-{digest}"
    candidate = records.get(resolved.candidate_record_ids[0])
    candidate_file_state_ids = (
        list(
            dict.fromkeys(
                [
                    *candidate.file_state_record_ids,
                    *candidate.value.file_state_record_ids,
                    *([candidate.file_state_record_id] if candidate.file_state_record_id else []),
                    *(
                        [candidate.value.file_state_record_id]
                        if candidate.value.file_state_record_id
                        else []
                    ),
                ]
            )
        )
        if isinstance(candidate, CandidateRecord)
        else []
    )
    evaluated_record_ids = verification_decision_citations(projection, node_id, resolved=resolved)[
        "evaluated_record_ids"
    ]
    requirement_read_set = [
        identity
        for record_id in resolved.canonical_requirement_record_ids
        if isinstance(requirement := records.get(record_id), RequirementRecord)
        for identity in (
            record_id,
            requirement.value.id,
            requirement.value.version,
            requirement.producer_node_id,
        )
        if identity is not None
    ]
    judgment_content = VerificationJudgmentArtifact(
        decision_request_id=decision_request_id,
        semantic_stage=resolved.semantic_stage,
        candidate_record_ids=resolved.candidate_record_ids,
        obligations=resolved.obligation_table,
        mandatory_check_receipts=resolved.mandatory_check_receipts,
        evidence_aliases=evidence,
        findings=findings,
        outcome=outcome,
    )
    judgment_record_id = f"verification-judgment-{digest}"
    judgment_record = SemanticArtifactRecord.model_validate(
        {
            "record_id": judgment_record_id,
            "record_kind": "graph_record",
            "record_type": "semantic_artifact",
            "schema_version": VERIFICATION_JUDGMENT_SCHEMA_VERSION,
            "producer_node_id": node_id,
            "port": "semantic_artifact",
            "schema": "SemanticArtifact",
            "value": {
                "semantic_role": "verification_judgment",
                "schema_id": VERIFICATION_JUDGMENT_SCHEMA_ID,
                "schema_version": VERIFICATION_JUDGMENT_SCHEMA_VERSION,
                "content": judgment_content.model_dump(mode="json"),
                "provenance": {
                    "source": "decision_compiler",
                    "decision_request_id": decision_request_id,
                },
                "source_record_ids": list(
                    dict.fromkeys(
                        [
                            *(item.record_id for item in resolved.bound_inputs),
                            *evaluated_record_ids,
                        ]
                    )
                ),
                "requirement_ids": [row.requirement_id for row in report_grades],
                "task_region_id": (node_payload_view(projection, node_id) or {}).get(
                    "task_region_id"
                ),
                "validation_status": "validated",
                "authority_status": "accepted",
            },
        }
    )
    report = VerificationReportRecord.model_validate(
        {
            "record_id": f"verification-{digest}",
            "record_kind": "verification",
            "record_type": "verification_report",
            "producer_node_id": node_id,
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": resolved.candidate_record_ids[0],
            "outcome": outcome,
            "value": {
                "outcome": outcome,
                "grades": report_grades,
                "reason": "typed verifier judgment",
                "judgment_artifact_record_id": judgment_record_id,
            },
            "candidate_record_id": resolved.candidate_record_ids[0],
            "candidate_record_ids": list(resolved.candidate_record_ids),
            "file_state_record_ids": candidate_file_state_ids,
            "evaluated_record_ids": evaluated_record_ids,
            "evidence": {"judgment_artifact_record_id": judgment_record_id},
        }
    )
    record = DecisionAnswerRecord(
        record_id=f"decision-answer-{digest}",
        record_kind="graph_record",
        record_type="decision_answer",
        producer_node_id=node_id,
        producer_port="decision",
        port="decision",
        schema="DecisionAnswer",
        schema_version=VERIFICATION_DECISION_SCHEMA_VERSION,
        value=DecisionAnswerValue(
            interaction_contract="decision-v1",
            family="verification_decision",
            decision_request_id=decision_request_id,
            answer_schema_id=VERIFICATION_DECISION_SCHEMA_ID,
            answer_schema_version=VERIFICATION_DECISION_SCHEMA_VERSION,
            answer_schema_sha256=verification_decision_schema_sha256(),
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
        ops=(),
        decision_record=record,
        semantic_records=(judgment_record,),
        verification_record=report,
        bound_inputs=resolved.bound_inputs,
        read_set=tuple(
            dict.fromkeys(
                [
                    *bound_decision_read_set(projection, node_id, resolved.bound_inputs),
                    *(
                        evidence[alias]
                        for alias in sorted(evidence, key=lambda alias: int(alias[1:]))
                    ),
                    *(
                        record_id
                        for item in resolved.predecessor_batches
                        for record_id in item.evidence_record_ids()
                    ),
                    *requirement_read_set,
                    *(
                        [
                            resolved.batch_assessment.plan_record_id,
                            resolved.batch_assessment.plan_verification_record_id,
                        ]
                        if resolved.batch_assessment is not None
                        else []
                    ),
                ]
            )
        ),
        disposition="verification_decision",
        completion_state="completed",
    )


__all__ = [
    "FinalAuditPredecessorHandoff",
    "MandatoryCheckReceipt",
    "ResolvedVerificationDecisionContext",
    "VERIFICATION_JUDGMENT_SCHEMA_ID",
    "VERIFICATION_JUDGMENT_SCHEMA_VERSION",
    "VerificationJudgmentArtifact",
    "VerificationObligation",
    "compile_verification_decision",
    "final_audit_predecessor_handoffs",
    "dependent_candidate_lineage",
    "resolve_verification_decision_context",
    "verification_judgment_declaration",
    "verification_decision_citations",
]
