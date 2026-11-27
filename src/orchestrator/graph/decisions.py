"""Decision-v1 context resolution, compilation, and receipt acceptance.

Authored answer contracts and schema identity live in
:mod:`orchestrator.graph.decision_contracts`; this facade retains the runtime
authority and compatibility entry points.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    TypeAdapter,
    field_serializer,
    field_validator,
    model_validator,
)

from orchestrator.config import SemanticArtifactSchemaConfig
from orchestrator.graph.boundary_types import validate_sha256
from orchestrator.graph.decision_contracts import (
    BATCH_DECISION_SCHEMA_ID,
    BATCH_DECISION_SCHEMA_VERSION,
    Batch,
    BatchDecision,
    BatchKey,
    BatchRefinement,
    Blocker,
    CheckChoice,
    CorrectionDecision,
    CORRECTION_DECISION_SCHEMA_ID,
    CORRECTION_DECISION_SCHEMA_VERSION,
    DECISION_FAMILY_CATALOG,
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    DecisionFamilyContract,
    DecisionFamilyName,
    DiscoveryBrief,
    DISCOVERY_BRIEF_SCHEMA_ID,
    DISCOVERY_BRIEF_SCHEMA_VERSION,
    EvidenceAlias,
    Finding,
    ImplementationPlan,
    ObligationAlias,
    ScopeItemAlias,
    PlanAmendment,
    ReplacePlanCorrectionDecision,
    ReliablePlanCheckDecision,
    RequirementAlias,
    VerificationDecision,
    VERIFICATION_DECISION_SCHEMA_ID,
    VERIFICATION_DECISION_SCHEMA_VERSION,
    WorkResult,
    WORK_RESULT_SCHEMA_ID,
    WORK_RESULT_SCHEMA_VERSION,
    DecisionModel,
    batch_decision_schema,
    batch_decision_schema_sha256,
    correction_decision_schema,
    correction_decision_schema_sha256,
    decision_answer_schema,
    is_decision_family_name,
    decision_plan_schema,
    decision_plan_schema_sha256,
    discovery_brief_schema,
    discovery_brief_schema_sha256,
    reliable_plan_check_decision_tool_schema,
    verification_decision_schema,
    verification_decision_schema_sha256,
    work_result_schema_sha256,
    work_result_schema,
    require_non_whitespace,
)
from orchestrator.graph.models import (
    FileStateRecord,
    RequirementRecord,
    StoredArtifactRef,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.projection_queries import output_record_payloads_view
from orchestrator.graph.projection_collections import (
    FrozenJsonValue,
    FrozenMap,
    freeze_json,
    thaw_json,
)
from orchestrator.graph.decision_support import (
    required_batch_commands_view,
    validate_plan_required_commands,
    validate_required_batch_checks,
    DecisionApplicability,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    DECISION_COMPILER_CONTRACT_VERSION,
    canonical_decision_answer_hash,
    decision_recovery_uses_legacy_contract,
    resolve_decision_applicability,
)
from orchestrator.graph.batch_decision import (
    ResolvedBatchDecisionContext,
    compile_batch_decision,
    resolve_batch_decision_context,
)
from orchestrator.graph.discovery_brief import (
    ResolvedDiscoveryBriefContext,
    compile_discovery_brief,
    resolve_discovery_brief_context,
)
from orchestrator.graph.implementation_plan import (
    ImplementationPlanCompilation,
    ResolvedImplementationPlanContext,
    compile_implementation_plan,
    resolve_implementation_plan_context,
)
from orchestrator.graph.correction_decision import (
    ResolvedCorrectionDecisionContext,
    compile_correction_decision,
    resolve_correction_decision_context,
)
from orchestrator.graph.verification_decision import (
    MandatoryCheckReceipt,
    ResolvedVerificationDecisionContext,
    VERIFICATION_JUDGMENT_SCHEMA_ID,
    VERIFICATION_JUDGMENT_SCHEMA_VERSION,
    VerificationJudgmentArtifact,
    VerificationObligation,
    compile_verification_decision,
    resolve_verification_decision_context,
    verification_judgment_declaration,
)
from orchestrator.graph.work_result import (
    ResolvedWorkResultContext,
    compile_work_result,
    resolve_work_result_context,
)


_DecisionModel = DecisionModel
_require_non_whitespace = require_non_whitespace


def decision_plan_declaration() -> SemanticArtifactSchemaConfig:
    """Build the exact generated declaration frozen into decision-v1 snapshots."""
    return SemanticArtifactSchemaConfig(
        schema_id=DECISION_PLAN_SCHEMA_ID,
        version=DECISION_PLAN_SCHEMA_VERSION,
        semantic_role="implementation_plan",
        json_schema=decision_plan_schema(),
    )


ResolvedDecisionContext: TypeAlias = (
    ResolvedDiscoveryBriefContext
    | ResolvedImplementationPlanContext
    | ResolvedBatchDecisionContext
    | ResolvedCorrectionDecisionContext
    | ResolvedVerificationDecisionContext
    | ResolvedWorkResultContext
)


def resolve_decision_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedDecisionContext:
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None:
        raise DecisionContractResolutionError("node is not a decision-v1 target")
    if applicability.family == "discovery_brief":
        return resolve_discovery_brief_context(projection, node_id)
    if applicability.family == "implementation_plan":
        return resolve_implementation_plan_context(projection, node_id)
    if applicability.family == "batch_decision":
        return resolve_batch_decision_context(projection, node_id)
    if applicability.family == "correction_decision":
        return resolve_correction_decision_context(projection, node_id)
    if applicability.family == "verification_decision":
        return resolve_verification_decision_context(projection, node_id)
    if applicability.family == "work_result":
        return resolve_work_result_context(projection, node_id)
    raise DecisionContractResolutionError(
        f"decision family {applicability.family!r} is not activated"
    )


def decision_answer_schema_for_node(
    projection: GraphProjection,
    node_id: str,
) -> tuple[str, int, str, dict[str, Any]]:
    """Resolve the exact advertised schema and identity from frozen node inputs."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or not is_decision_family_name(applicability.family):
        raise DecisionContractResolutionError("node is not a decision-v1 target")
    supplied_paths = None
    correction_phase = None
    correction_scope_aliases = None
    if applicability.family == "discovery_brief":
        supplied_paths = resolve_discovery_brief_context(projection, node_id).scope_choices
    elif applicability.family == "correction_decision":
        correction_context = resolve_correction_decision_context(projection, node_id)
        correction_phase = correction_context.phase
        correction_scope_aliases = correction_context.scope_item_aliases()
    return decision_answer_schema(
        applicability.family,
        supplied_paths=supplied_paths,
        correction_phase=correction_phase,
        correction_scope_aliases=correction_scope_aliases,
    )


def decision_plan_requirement_catalogue_for_node(
    projection: GraphProjection, node_id: str
) -> list[dict[str, str]]:
    """Exact frozen plan selectors for initial plans, replacements and amendments."""
    context = resolve_decision_context(projection, node_id)
    if isinstance(context, ResolvedImplementationPlanContext):
        aliases, texts = context.requirement_alias_order, context.requirement_texts
    elif isinstance(context, ResolvedCorrectionDecisionContext):
        aliases, texts = context.plan_requirement_alias_order, context.plan_requirement_texts
    elif isinstance(context, ResolvedBatchDecisionContext):
        aliases = context.plan_requirement_alias_order
        records = output_record_payloads_view(projection)
        texts_list: list[str] = []
        for record_id in context.ordered_plan_requirement_record_ids:
            record = records.get(record_id)
            if not isinstance(record, RequirementRecord):
                raise DecisionContractResolutionError(
                    "required plan requirement catalogue record is unavailable"
                )
            texts_list.append(record.value.text)
        texts = tuple(texts_list)
    else:
        raise DecisionContractResolutionError("node does not author implementation plans")
    if not aliases or len(aliases) != len(texts):
        raise DecisionContractResolutionError("required plan requirement catalogue is incomplete")
    return [{"alias": alias, "text": text} for alias, text in zip(aliases, texts, strict=True)]


def decision_submission_schema_for_node(
    projection: GraphProjection, node_id: str
) -> dict[str, Any]:
    """Contextual transport constraints; canonical schema identities remain unchanged."""
    _schema_id, _version, _hash, schema = decision_answer_schema_for_node(projection, node_id)
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is not None and applicability.family in {
        "implementation_plan",
        "correction_decision",
        "batch_decision",
    }:
        aliases = [
            row["alias"]
            for row in decision_plan_requirement_catalogue_for_node(projection, node_id)
        ]
        # All plan-bearing variants reference this same canonical Batch definition.
        batch = schema.get("$defs", {}).get("Batch")
        if batch is not None:
            items = batch["properties"]["requirements"]["items"]
            batch["properties"]["requirements"]["items"] = {"enum": aliases, **items}
    return schema


def validate_decision_requirement_aliases(
    projection: GraphProjection, node_id: str, answer: Mapping[str, Any]
) -> None:
    """Validate supplied selectors before parsing without revalidating unrelated fields.

    Canonical Pydantic parsing remains authoritative for the complete answer.
    In particular, its exactly-one non-null command choice accepts canonical
    serialized nulls that the author-facing tool schema does not advertise.
    """
    allowed = [
        row["alias"] for row in decision_plan_requirement_catalogue_for_node(projection, node_id)
    ]
    applicability = resolve_decision_applicability(projection, node_id)
    batches: object = None
    if applicability is not None and applicability.family == "implementation_plan":
        batches = answer.get("batches")
    elif answer.get("disposition") == "replace_plan":
        plan = answer.get("plan")
        if isinstance(plan, Mapping):
            batches = cast(Mapping[str, Any], plan).get("batches")
    elif isinstance(answer.get("disposition"), str) and answer.get("disposition") in {
        "revise_plan",
        "plan_revision",
    }:
        amendment = answer.get("amendment")
        if isinstance(amendment, Mapping):
            batches = cast(Mapping[str, Any], amendment).get("additional_batches")
    if not isinstance(batches, list):
        return
    for batch in cast(list[object], batches):
        if not isinstance(batch, Mapping):
            continue
        requirements = cast(Mapping[str, Any], batch).get("requirements")
        if not isinstance(requirements, list):
            continue
        unknown = [value for value in cast(list[object], requirements) if value not in allowed]
        if unknown:
            raise ValueError(
                f"unknown requirement aliases: {unknown}; valid requirement aliases: {allowed}"
            )


def canonical_decision_answer(
    family: Literal[
        "discovery_brief",
        "implementation_plan",
        "batch_decision",
        "correction_decision",
        "verification_decision",
        "work_result",
    ],
    answer: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate one authored answer through its canonical Pydantic owner."""
    if family == "discovery_brief":
        return DiscoveryBrief.model_validate(dict(answer)).model_dump(mode="json")
    if family == "implementation_plan":
        return ImplementationPlan.model_validate(dict(answer)).model_dump(mode="json")
    if family == "correction_decision":
        return cast(
            BaseModel, TypeAdapter(CorrectionDecision).validate_python(dict(answer))
        ).model_dump(mode="json")
    if family == "verification_decision":
        return VerificationDecision.model_validate(dict(answer)).model_dump(mode="json")
    if family == "work_result":
        return cast(BaseModel, TypeAdapter(WorkResult).validate_python(dict(answer))).model_dump(
            mode="json"
        )
    parsed = cast(BatchDecision, TypeAdapter(BatchDecision).validate_python(dict(answer)))
    return parsed.model_dump(mode="json")


def compile_decision(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Compile only the decision family selected by frozen graph authority."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None:
        raise DecisionContractResolutionError("node is not a decision-v1 target")
    if applicability.family == "discovery_brief":
        return compile_discovery_brief(
            projection,
            node_id=node_id,
            decision_request_id=decision_request_id,
            base_graph_position=base_graph_position,
            answer=answer,
        )
    if applicability.family == "batch_decision":
        return compile_batch_decision(
            projection,
            node_id=node_id,
            decision_request_id=decision_request_id,
            base_graph_position=base_graph_position,
            answer=answer,
        )
    if applicability.family == "correction_decision":
        return compile_correction_decision(
            projection,
            node_id=node_id,
            decision_request_id=decision_request_id,
            base_graph_position=base_graph_position,
            answer=answer,
        )
    if applicability.family == "verification_decision":
        return compile_verification_decision(
            projection,
            node_id=node_id,
            decision_request_id=decision_request_id,
            base_graph_position=base_graph_position,
            answer=answer,
        )
    if applicability.family == "work_result":
        return compile_work_result(
            projection,
            node_id=node_id,
            decision_request_id=decision_request_id,
            base_graph_position=base_graph_position,
            answer=answer,
        )
    raise DecisionContractResolutionError(
        f"decision family {applicability.family!r} is not activated"
    )


class DecisionSubmissionRequest(_DecisionModel):
    decision_request_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    routine_snapshot_record_id: str = Field(min_length=1)
    interaction_contract: Literal["decision-v1"]
    answer_schema_id: str = Field(min_length=1)
    answer_schema_version: StrictInt = Field(ge=1)
    answer_schema_sha256: str
    compiler_contract_version: Literal[1]
    question_context_ref: StoredArtifactRef
    question_context_sha256: str
    bound_inputs: Annotated[tuple[DecisionBoundInput, ...], Field(min_length=1)]

    @field_validator("bound_inputs", mode="before")
    @classmethod
    def freeze_bound_inputs(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    @field_validator(
        "decision_request_id",
        "execution_id",
        "routine_snapshot_record_id",
        "answer_schema_id",
    )
    @classmethod
    def trusted_identity_is_substantive(cls, value: str, info: Any) -> str:
        return _require_non_whitespace(value, info.field_name)

    @field_validator("answer_schema_sha256", "question_context_sha256")
    @classmethod
    def hashes_are_canonical(cls, value: str) -> str:
        return validate_sha256(value)

    @model_validator(mode="after")
    def context_ref_matches_hash(self) -> "DecisionSubmissionRequest":
        if self.question_context_ref.content_hash != self.question_context_sha256:
            raise ValueError("question context reference does not match its hash")
        if self.question_context_ref.artifact_id != self.question_context_sha256:
            raise ValueError("question context reference must be content-addressed")
        identities = [(item.port, item.record_id) for item in self.bound_inputs]
        if len(identities) != len(set(identities)):
            raise ValueError("bound inputs must not duplicate a port/record identity")
        snapshot_rows = [item for item in self.bound_inputs if item.port == "routine_snapshot"]
        if len(snapshot_rows) != 1:
            raise ValueError("bound inputs must include exactly one routine snapshot port row")
        snapshot = snapshot_rows[0]
        if (
            snapshot.record_id != self.routine_snapshot_record_id
            or snapshot.record_type != "routine_snapshot"
            or snapshot.schema_name != "RoutineSnapshot"
            or snapshot.schema_version is not None
        ):
            raise ValueError("routine snapshot bound input has an invalid record contract")
        return self


class DecisionSubmissionEnvelope(_DecisionModel):
    format: Literal["decision-submission-v1"]
    request: DecisionSubmissionRequest
    answer_attempt_id: str = Field(min_length=1)
    answer: FrozenMap[str, FrozenJsonValue]
    answer_sha256: str
    # Runtime-owned capture, sealed by the callback payload hash. It is not
    # part of any authored answer/tool schema. Omit absent historical values
    # so decoding old payloads preserves their exact serialized identity.
    runtime_file_state: FileStateRecord | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("answer", mode="before")
    @classmethod
    def freeze_answer(cls, value: object) -> FrozenMap[str, FrozenJsonValue]:
        frozen = freeze_json(value)
        if type(frozen) is not FrozenMap:
            raise ValueError("answer must be a JSON object")
        return cast(FrozenMap[str, FrozenJsonValue], frozen)

    @field_serializer("answer")
    def serialize_answer(self, value: FrozenMap[str, FrozenJsonValue]) -> dict[str, Any]:
        thawed = thaw_json(value)
        if not isinstance(thawed, dict):
            raise ValueError("answer must be a JSON object")
        return thawed

    @field_serializer("runtime_file_state")
    def serialize_runtime_file_state(self, value: FileStateRecord | None) -> dict[str, Any] | None:
        return value.model_dump(mode="json", by_alias=True) if value is not None else None

    @field_validator("answer_attempt_id")
    @classmethod
    def answer_attempt_identity_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "answer_attempt_id")

    @field_validator("answer_sha256")
    @classmethod
    def answer_hash_is_canonical(cls, value: str) -> str:
        return validate_sha256(value)

    @model_validator(mode="after")
    def answer_matches_hash(self) -> "DecisionSubmissionEnvelope":
        if canonical_decision_answer_hash(self.answer) != self.answer_sha256:
            raise ValueError("answer_sha256 does not match canonical answer")
        if self.runtime_file_state is not None:
            answer = thaw_json(self.answer)
            decision = answer.get("decision") if isinstance(answer, dict) else None
            if (
                self.request.answer_schema_id != WORK_RESULT_SCHEMA_ID
                or not isinstance(decision, dict)
                or decision.get("status") != "ready"
                or self.runtime_file_state.record_id != f"file-state-{self.request.execution_id}"
            ):
                raise ValueError("runtime file-state requires its ready work-result execution")
        return self


class LegacySubmissionPayload(BaseModel):
    """Explicit decoder for the established output-record callback payload."""

    model_config = ConfigDict(extra="allow", frozen=True)

    output_records: tuple[dict[str, Any], ...] = ()

    @model_validator(mode="before")
    @classmethod
    def nonempty_payload_declares_records(cls, value: object) -> object:
        if isinstance(value, Mapping):
            payload = dict(cast(Mapping[str, Any], value))
            if payload and "output_records" not in payload:
                raise ValueError("non-empty legacy submission requires output_records")
            return payload
        return value


DecodedSubmissionPayload: TypeAlias = DecisionSubmissionEnvelope | LegacySubmissionPayload


def decode_submission_payload(
    payload: Mapping[str, Any],
    *,
    interaction_contract: Literal["legacy", "decision-v1"],
) -> DecodedSubmissionPayload:
    """Decode only the payload shape selected by trusted frozen authority."""
    if interaction_contract == "decision-v1":
        return DecisionSubmissionEnvelope.model_validate(dict(payload))
    if interaction_contract == "legacy":
        return LegacySubmissionPayload.model_validate(dict(payload))
    raise ValueError(f"unknown agent interaction contract: {interaction_contract}")


__all__ = [
    "required_batch_commands_view",
    "validate_plan_required_commands",
    "validate_required_batch_checks",
    "BATCH_DECISION_SCHEMA_ID",
    "BATCH_DECISION_SCHEMA_VERSION",
    "CORRECTION_DECISION_SCHEMA_ID",
    "CORRECTION_DECISION_SCHEMA_VERSION",
    "Batch",
    "BatchDecision",
    "BatchKey",
    "BatchRefinement",
    "Blocker",
    "CheckChoice",
    "CorrectionDecision",
    "DECISION_COMPILER_CONTRACT_VERSION",
    "DECISION_FAMILY_CATALOG",
    "DECISION_PLAN_SCHEMA_ID",
    "DECISION_PLAN_SCHEMA_VERSION",
    "DecisionFamilyContract",
    "DecisionFamilyName",
    "DISCOVERY_BRIEF_SCHEMA_ID",
    "DISCOVERY_BRIEF_SCHEMA_VERSION",
    "VERIFICATION_DECISION_SCHEMA_ID",
    "VERIFICATION_DECISION_SCHEMA_VERSION",
    "VERIFICATION_JUDGMENT_SCHEMA_ID",
    "VERIFICATION_JUDGMENT_SCHEMA_VERSION",
    "WORK_RESULT_SCHEMA_ID",
    "WORK_RESULT_SCHEMA_VERSION",
    "DecisionApplicability",
    "DecisionCompilation",
    "DecisionBoundInput",
    "DecisionContractResolutionError",
    "DecisionSubmissionEnvelope",
    "DecisionSubmissionRequest",
    "DiscoveryBrief",
    "EvidenceAlias",
    "Finding",
    "ImplementationPlan",
    "ImplementationPlanCompilation",
    "LegacySubmissionPayload",
    "MandatoryCheckReceipt",
    "ObligationAlias",
    "ScopeItemAlias",
    "PlanAmendment",
    "ReplacePlanCorrectionDecision",
    "ReliablePlanCheckDecision",
    "ResolvedBatchDecisionContext",
    "ResolvedCorrectionDecisionContext",
    "ResolvedDiscoveryBriefContext",
    "ResolvedImplementationPlanContext",
    "ResolvedVerificationDecisionContext",
    "ResolvedWorkResultContext",
    "RequirementAlias",
    "VerificationDecision",
    "VerificationJudgmentArtifact",
    "VerificationObligation",
    "WorkResult",
    "batch_decision_schema",
    "batch_decision_schema_sha256",
    "correction_decision_schema",
    "correction_decision_schema_sha256",
    "canonical_decision_answer",
    "canonical_decision_answer_hash",
    "compile_batch_decision",
    "compile_correction_decision",
    "compile_decision",
    "compile_discovery_brief",
    "compile_implementation_plan",
    "compile_work_result",
    "decision_answer_schema",
    "decision_answer_schema_for_node",
    "decision_submission_schema_for_node",
    "validate_decision_requirement_aliases",
    "decision_plan_requirement_catalogue_for_node",
    "is_decision_family_name",
    "decision_recovery_uses_legacy_contract",
    "decision_plan_declaration",
    "decision_plan_schema",
    "decision_plan_schema_sha256",
    "discovery_brief_schema",
    "discovery_brief_schema_sha256",
    "decode_submission_payload",
    "reliable_plan_check_decision_tool_schema",
    "resolve_decision_applicability",
    "resolve_batch_decision_context",
    "resolve_correction_decision_context",
    "resolve_decision_context",
    "resolve_discovery_brief_context",
    "resolve_implementation_plan_context",
    "resolve_verification_decision_context",
    "verification_decision_schema",
    "verification_decision_schema_sha256",
    "verification_judgment_declaration",
    "work_result_schema",
    "work_result_schema_sha256",
    "resolve_work_result_context",
]
