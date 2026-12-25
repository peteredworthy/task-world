"""Graph-owned authored decision contracts and schema identity.

This module owns model-authored answer shapes and their immutable schema
identity. Runtime context resolution, compilation, and receipt acceptance stay
in :mod:`orchestrator.graph.decisions`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue

from orchestrator.graph.command_bindings import (
    check_command_definition_tool_schema,
    check_command_invocation,
)


DECISION_PLAN_SCHEMA_ID = "orchestrator.reliable-plan.decision-plan"
DECISION_PLAN_SCHEMA_VERSION = 1
BATCH_DECISION_SCHEMA_ID = "orchestrator.reliable-plan.batch-decision"
BATCH_DECISION_SCHEMA_VERSION = 2
CORRECTION_DECISION_SCHEMA_ID = "orchestrator.reliable-plan.correction-decision"
CORRECTION_DECISION_SCHEMA_VERSION = 3
VERIFICATION_DECISION_SCHEMA_ID = "orchestrator.reliable-plan.verification-decision"
VERIFICATION_DECISION_SCHEMA_VERSION = 1
DISCOVERY_BRIEF_SCHEMA_ID = "orchestrator.reliable-plan.discovery-brief"
DISCOVERY_BRIEF_SCHEMA_VERSION = 3
WORK_RESULT_SCHEMA_ID = "orchestrator.reliable-plan.work-result"
WORK_RESULT_SCHEMA_VERSION = 1


RequirementAlias: TypeAlias = Annotated[str, Field(pattern=r"^r[1-9][0-9]*$")]
EvidenceAlias: TypeAlias = Annotated[str, Field(pattern=r"^e[1-9][0-9]*$")]
ObligationAlias: TypeAlias = Annotated[str, Field(pattern=r"^o[1-9][0-9]*$")]
ScopeItemAlias: TypeAlias = Annotated[str, Field(pattern=r"^s[1-9][0-9]*$")]
BatchKey: TypeAlias = Annotated[
    str,
    Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]
NonEmptyText: TypeAlias = Annotated[str, Field(min_length=1)]


class _DecisionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


DecisionModel = _DecisionModel


def _require_non_whitespace(value: str, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must contain non-whitespace text")
    return value


require_non_whitespace = _require_non_whitespace


def _require_non_whitespace_items(values: list[str], field_name: str) -> list[str]:
    for index, value in enumerate(values):
        if not value.strip():
            raise ValueError(f"{field_name}[{index}] must contain non-whitespace text")
    return values


def _require_unique(values: list[str], field_name: str) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError(f"{field_name} must not contain duplicates")
    return values


class CheckChoice(_DecisionModel):
    """One executable check choice without controller-owned identities."""

    name: NonEmptyText
    command_binding: Literal["dynamic_feature_hidden_oracle"] | None = None
    command_definition: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def name_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "name")

    @field_validator("command_definition")
    @classmethod
    def explicit_command_is_executable(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and check_command_invocation(value) is None:
            raise ValueError("command_definition requires non-empty argv, cmd, or command")
        return value

    @model_validator(mode="after")
    def command_is_declared(self) -> "CheckChoice":
        if (self.command_binding is None) == (self.command_definition is None):
            raise ValueError("check requires exactly one command binding or command definition")
        return self

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: Any,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        """Expose the existing extensible command syntax from the owning model."""
        schema = handler(core_schema)
        properties = cast(dict[str, dict[str, Any]], schema["properties"])
        binding_schema = properties["command_binding"]
        binding_alternatives = cast(list[dict[str, Any]], binding_schema.pop("anyOf"))
        non_null_bindings = [
            alternative for alternative in binding_alternatives if alternative.get("type") != "null"
        ]
        if len(non_null_bindings) != 1:
            raise RuntimeError("unexpected nullable schema for command_binding")
        properties["command_binding"] = {
            **non_null_bindings[0],
            "title": binding_schema["title"],
        }
        properties["command_definition"] = {
            **check_command_definition_tool_schema(),
            "title": properties["command_definition"]["title"],
        }
        schema["oneOf"] = [
            {"required": ["command_binding"]},
            {"required": ["command_definition"]},
        ]
        return schema


# The old macro-local name remains import-compatible while CheckChoice is now
# the sole owning class.
ReliablePlanCheckDecision = CheckChoice


class Blocker(_DecisionModel):
    reason: NonEmptyText
    needed_information: Annotated[list[NonEmptyText], Field(min_length=1)]
    evidence: list[EvidenceAlias]

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")

    @field_validator("needed_information")
    @classmethod
    def needed_information_is_substantive(cls, values: list[str]) -> list[str]:
        return _require_unique(
            _require_non_whitespace_items(values, "needed_information"),
            "needed_information",
        )

    @field_validator("evidence")
    @classmethod
    def evidence_is_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "evidence")


class Batch(_DecisionModel):
    key: BatchKey
    objective: NonEmptyText
    scope: Annotated[list[NonEmptyText], Field(min_length=1)]
    requirements: Annotated[list[RequirementAlias], Field(min_length=1)]
    depends_on: list[BatchKey] = Field(default_factory=list)
    acceptance: Annotated[list[NonEmptyText], Field(min_length=1)]
    checks: Annotated[list[CheckChoice], Field(min_length=1)]
    review_points: list[NonEmptyText] = Field(default_factory=list)

    @field_validator("objective")
    @classmethod
    def objective_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "objective")

    @field_validator("scope", "acceptance", "review_points")
    @classmethod
    def text_lists_are_substantive(cls, values: list[str], info: Any) -> list[str]:
        return _require_unique(
            _require_non_whitespace_items(values, info.field_name),
            info.field_name,
        )

    @field_validator("requirements", "depends_on")
    @classmethod
    def alias_lists_are_unique(cls, values: list[str], info: Any) -> list[str]:
        return _require_unique(values, info.field_name)


class ImplementationPlan(_DecisionModel):
    summary: NonEmptyText
    batches: Annotated[list[Batch], Field(min_length=1)]

    @field_validator("summary")
    @classmethod
    def summary_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "summary")

    @model_validator(mode="after")
    def batch_graph_is_complete_and_acyclic(self) -> "ImplementationPlan":
        keys = [batch.key for batch in self.batches]
        if len(keys) != len(set(keys)):
            raise ValueError("batches must use unique keys")
        known = set(keys)
        for batch in self.batches:
            dangling = [dependency for dependency in batch.depends_on if dependency not in known]
            if dangling:
                raise ValueError(
                    f"batch {batch.key!r} has unknown dependencies: {', '.join(dangling)}"
                )
        dependencies = {batch.key: tuple(batch.depends_on) for batch in self.batches}
        visiting: list[str] = []
        visited: set[str] = set()

        def visit(key: str) -> None:
            if key in visiting:
                cycle = " -> ".join([*visiting[visiting.index(key) :], key])
                raise ValueError(f"batch dependency cycle: {cycle}")
            if key in visited:
                return
            visiting.append(key)
            for dependency in dependencies[key]:
                visit(dependency)
            visiting.pop()
            visited.add(key)

        for key in keys:
            visit(key)
        return self


class DiscoveryBrief(_DecisionModel):
    questions: list[NonEmptyText] = Field(
        description=(
            "Unanswered facts needed to decide a safe implementation plan. These become "
            "mandatory discovery obligations; the read-only discovery worker must record "
            "their answers in the plan summary. Supply [] when the provided facts suffice "
            "and explain why in rationale; do not invent uncertainty or require future "
            "implementation results."
        )
    )
    rationale: NonEmptyText
    paths_to_inspect: list[NonEmptyText] = Field(
        default_factory=list,
        description=(
            "Select exact paths from available_choices to inspect before planning. "
            "Use paths, not requirement descriptions or topics. Omit this field or use [] "
            "to inspect all supplied paths; when none are supplied, use []."
        ),
    )

    @field_validator("rationale")
    @classmethod
    def rationale_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "rationale")

    @field_validator("questions", "paths_to_inspect")
    @classmethod
    def lists_are_substantive(cls, values: list[str], info: Any) -> list[str]:
        return _require_unique(
            _require_non_whitespace_items(values, info.field_name),
            info.field_name,
        )


class BatchRefinement(_DecisionModel):
    """Refine a pending batch conservatively; omitted fields retain their existing values."""

    batch: BatchKey
    objective: NonEmptyText | None = None
    scope: Annotated[list[NonEmptyText], Field(min_length=1)] | None = Field(
        default=None, description="Optional narrowing of the existing batch scope; never widen it."
    )
    acceptance: list[NonEmptyText] = Field(
        default_factory=list, description="Additions only; omit existing acceptance obligations."
    )
    checks: list[CheckChoice] = Field(
        default_factory=lambda: cast(list[CheckChoice], []),
        description="Additions only; omit checks already present in the batch.",
    )
    review_points: list[NonEmptyText] = Field(
        default_factory=list, description="Additions only; omit existing review points."
    )
    depends_on: list[BatchKey] = Field(
        default_factory=list, description="Additions only, naming preceding batches."
    )

    @field_validator("objective")
    @classmethod
    def optional_objective_is_substantive(cls, value: str | None) -> str | None:
        return None if value is None else _require_non_whitespace(value, "objective")

    @field_validator("scope", "acceptance", "review_points")
    @classmethod
    def text_lists_are_substantive(cls, values: list[str] | None, info: Any) -> list[str] | None:
        if values is None:
            return None
        return _require_unique(
            _require_non_whitespace_items(values, info.field_name),
            info.field_name,
        )

    @field_validator("depends_on")
    @classmethod
    def dependencies_are_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "depends_on")

    @model_validator(mode="after")
    def contains_a_change(self) -> "BatchRefinement":
        if (
            self.objective is None
            and self.scope is None
            and not self.acceptance
            and not self.checks
            and not self.review_points
            and not self.depends_on
        ):
            raise ValueError("batch refinement requires at least one actual change")
        return self


class PlanAmendment(_DecisionModel):
    """Preserve accepted authority and the completed prefix; propose only conservative changes."""

    refinements: list[BatchRefinement] = Field(
        default_factory=lambda: cast(list[BatchRefinement], []),
        description="Refine existing pending batch keys without dropping requirements or checks.",
    )
    additional_batches: list[Batch] = Field(
        default_factory=lambda: cast(list[Batch], []),
        description=(
            "Append new unique batch keys only; never replace an existing batch. "
            "Stay within the existing authorized scope and frozen batch budget."
        ),
    )

    @model_validator(mode="after")
    def contains_unique_changes(self) -> "PlanAmendment":
        if not self.refinements and not self.additional_batches:
            raise ValueError("plan amendment requires at least one actual change")
        targets = [refinement.batch for refinement in self.refinements]
        if len(targets) != len(set(targets)):
            raise ValueError("plan amendment must not repeat refinement targets")
        additions = [batch.key for batch in self.additional_batches]
        if len(additions) != len(set(additions)):
            raise ValueError("plan amendment must not repeat additional batch keys")
        if set(targets) & set(additions):
            raise ValueError("plan amendment cannot refine and add the same batch key")
        return self


class ProceedBatchDecision(_DecisionModel):
    disposition: Literal["proceed"]
    implementation_notes: str


class RevisePlanBatchDecision(_DecisionModel):
    disposition: Literal["revise_plan"]
    reason: NonEmptyText
    amendment: PlanAmendment

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")


class BlockedBatchDecision(_DecisionModel):
    disposition: Literal["blocked"]
    blocker: Blocker


BatchDecision: TypeAlias = Annotated[
    ProceedBatchDecision | RevisePlanBatchDecision | BlockedBatchDecision,
    Field(discriminator="disposition"),
]


class NoGapCorrectionDecision(_DecisionModel):
    disposition: Literal["no_gap"]
    reason: NonEmptyText
    evidence: Annotated[list[EvidenceAlias], Field(min_length=1)]

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")

    @field_validator("evidence")
    @classmethod
    def evidence_is_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "evidence")


class CorrectiveWorkDecision(_DecisionModel):
    disposition: Literal["corrective_work"]
    diagnosis: NonEmptyText
    remedy: NonEmptyText
    scope_items_to_repair: Annotated[
        list[ScopeItemAlias],
        Field(
            min_length=1,
            json_schema_extra={"uniqueItems": True},
            description=(
                "Select aliases from the supplied scope_item_choices. Each alias retains "
                "the exact meaning and constraints of its accepted scope item; describe "
                "the corrective work in diagnosis and remedy, not in this selector."
            ),
        ),
    ]
    evidence: Annotated[list[EvidenceAlias], Field(min_length=1)]

    @field_validator("diagnosis", "remedy")
    @classmethod
    def text_is_substantive(cls, value: str, info: Any) -> str:
        return _require_non_whitespace(value, info.field_name)

    @field_validator("scope_items_to_repair")
    @classmethod
    def scope_items_are_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "scope_items_to_repair")

    @field_validator("evidence")
    @classmethod
    def evidence_is_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "evidence")


class PlanRevisionCorrectionDecision(_DecisionModel):
    disposition: Literal["plan_revision"]
    reason: NonEmptyText
    amendment: PlanAmendment

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")


class EscalateCorrectionDecision(_DecisionModel):
    disposition: Literal["escalate"]
    blocker: Blocker


class ReplacePlanCorrectionDecision(_DecisionModel):
    """Replace a rejected initial proposal before any plan acceptance or effectful work."""

    disposition: Literal["replace_plan"]
    reason: NonEmptyText
    plan: ImplementationPlan = Field(
        description=(
            "Full corrected initial proposal, including unchanged batches and checks. "
            "Cover all frozen requirement aliases within the supplied batch budget. "
            "The replacement requires independent verification before any implementation."
        )
    )

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")


CorrectionDecision: TypeAlias = Annotated[
    NoGapCorrectionDecision
    | CorrectiveWorkDecision
    | PlanRevisionCorrectionDecision
    | ReplacePlanCorrectionDecision
    | EscalateCorrectionDecision,
    Field(discriminator="disposition"),
]

CorrectionPhase: TypeAlias = Literal["batch", "initial_plan", "plan_amendment"]

InitialPlanCorrectionDecision: TypeAlias = Annotated[
    ReplacePlanCorrectionDecision | EscalateCorrectionDecision,
    Field(discriminator="disposition"),
]
AcceptedPlanCorrectionDecision: TypeAlias = Annotated[
    NoGapCorrectionDecision
    | CorrectiveWorkDecision
    | PlanRevisionCorrectionDecision
    | EscalateCorrectionDecision,
    Field(discriminator="disposition"),
]
AmendmentCorrectionDecision: TypeAlias = Annotated[
    PlanRevisionCorrectionDecision | EscalateCorrectionDecision,
    Field(discriminator="disposition"),
]


class Finding(_DecisionModel):
    obligation: ObligationAlias
    grade: Literal["A", "B", "C", "D", "F"]
    reason: NonEmptyText
    evidence: list[EvidenceAlias]

    @field_validator("reason")
    @classmethod
    def reason_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "reason")

    @field_validator("evidence")
    @classmethod
    def evidence_is_unique(cls, values: list[str]) -> list[str]:
        return _require_unique(values, "evidence")


class VerificationDecision(_DecisionModel):
    findings: Annotated[list[Finding], Field(min_length=1)]

    @model_validator(mode="after")
    def obligations_are_unique(self) -> "VerificationDecision":
        aliases = [finding.obligation for finding in self.findings]
        if len(aliases) != len(set(aliases)):
            raise ValueError("findings must contain each obligation at most once")
        return self


class ReadyWorkResult(_DecisionModel):
    status: Literal["ready"]
    summary: NonEmptyText

    @field_validator("summary")
    @classmethod
    def summary_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "summary")


class BlockedWorkResult(_DecisionModel):
    status: Literal["blocked"]
    blocker: Blocker


WorkResult: TypeAlias = Annotated[
    ReadyWorkResult | BlockedWorkResult,
    Field(discriminator="status"),
]


@cache
def _schema_text(owner: Any) -> str:
    return json.dumps(TypeAdapter(owner).json_schema(mode="validation"))


def _schema_of(owner: Any) -> dict[str, Any]:
    """Return a fresh copy of the schema, which is generated once: that takes milliseconds."""
    return json.loads(_schema_text(owner))


def reliable_plan_check_decision_tool_schema() -> dict[str, Any]:
    """Return the schema generated by the single executable-check owner."""
    schema = _schema_of(CheckChoice)
    schema.pop("title", None)
    return schema


def decision_plan_schema() -> dict[str, Any]:
    """Generate the canonical decision-v1 implementation-plan content schema."""
    return _schema_of(ImplementationPlan)


@cache
def decision_plan_schema_sha256() -> str:
    encoded = json.dumps(
        decision_plan_schema(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def batch_decision_schema() -> dict[str, Any]:
    """Return the schema generated from the sole BatchDecision owner."""
    return _schema_of(BatchDecision)


def batch_decision_schema_sha256() -> str:
    encoded = json.dumps(
        batch_decision_schema(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def discovery_brief_schema(
    supplied_paths: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Bind the authored path selection to this question's exact supplied paths."""
    schema = _schema_of(DiscoveryBrief)
    if supplied_paths is not None:
        selection = schema["properties"]["paths_to_inspect"]
        if supplied_paths:
            selection["items"]["enum"] = list(supplied_paths)
        else:
            selection["maxItems"] = 0
    return schema


def discovery_brief_schema_sha256(supplied_paths: tuple[str, ...] | None = None) -> str:
    encoded = json.dumps(
        discovery_brief_schema(supplied_paths),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def correction_decision_schema(
    phase: CorrectionPhase | None = None, *, scope_item_aliases: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Return the schema generated from the canonical correction answer owner."""
    if phase == "initial_plan":
        schema = _schema_of(InitialPlanCorrectionDecision)
    elif phase == "batch":
        schema = _schema_of(AcceptedPlanCorrectionDecision)
    elif phase == "plan_amendment":
        schema = _schema_of(AmendmentCorrectionDecision)
    else:
        schema = _schema_of(CorrectionDecision)
    corrective = schema.get("$defs", {}).get("CorrectiveWorkDecision")
    if scope_item_aliases is not None and corrective is not None:
        selector = corrective["properties"]["scope_items_to_repair"]
        if scope_item_aliases:
            selector["items"]["enum"] = list(scope_item_aliases)
        else:
            selector["maxItems"] = 0
    return schema


def correction_decision_schema_sha256(
    phase: CorrectionPhase | None = None, *, scope_item_aliases: tuple[str, ...] | None = None
) -> str:
    encoded = json.dumps(
        correction_decision_schema(phase, scope_item_aliases=scope_item_aliases),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def verification_decision_schema() -> dict[str, Any]:
    """Return the schema generated from the canonical verifier answer owner."""
    return _schema_of(VerificationDecision)


def verification_decision_schema_sha256() -> str:
    encoded = json.dumps(
        verification_decision_schema(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def work_result_schema() -> dict[str, Any]:
    """Return the schema generated by the canonical worker result owner."""
    return _schema_of(WorkResult)


def work_result_schema_sha256() -> str:
    encoded = json.dumps(
        work_result_schema(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


DecisionFamilyName: TypeAlias = Literal[
    "discovery_brief",
    "implementation_plan",
    "batch_decision",
    "correction_decision",
    "verification_decision",
    "work_result",
]


@dataclass(frozen=True)
class DecisionFamilyContract:
    """Immutable schema identity/capability metadata for one answer family."""

    family: DecisionFamilyName
    schema_id: str
    version: int
    capabilities: frozenset[str]
    schema_factory: Callable[[], dict[str, Any]]
    hash_factory: Callable[[], str]


DECISION_FAMILY_CATALOG: tuple[DecisionFamilyContract, ...] = (
    DecisionFamilyContract(
        family="discovery_brief",
        schema_id=DISCOVERY_BRIEF_SCHEMA_ID,
        version=DISCOVERY_BRIEF_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=discovery_brief_schema,
        hash_factory=discovery_brief_schema_sha256,
    ),
    DecisionFamilyContract(
        family="implementation_plan",
        schema_id=DECISION_PLAN_SCHEMA_ID,
        version=DECISION_PLAN_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=decision_plan_schema,
        hash_factory=decision_plan_schema_sha256,
    ),
    DecisionFamilyContract(
        family="batch_decision",
        schema_id=BATCH_DECISION_SCHEMA_ID,
        version=BATCH_DECISION_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=batch_decision_schema,
        hash_factory=batch_decision_schema_sha256,
    ),
    DecisionFamilyContract(
        family="correction_decision",
        schema_id=CORRECTION_DECISION_SCHEMA_ID,
        version=CORRECTION_DECISION_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=correction_decision_schema,
        hash_factory=correction_decision_schema_sha256,
    ),
    DecisionFamilyContract(
        family="verification_decision",
        schema_id=VERIFICATION_DECISION_SCHEMA_ID,
        version=VERIFICATION_DECISION_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=verification_decision_schema,
        hash_factory=verification_decision_schema_sha256,
    ),
    DecisionFamilyContract(
        family="work_result",
        schema_id=WORK_RESULT_SCHEMA_ID,
        version=WORK_RESULT_SCHEMA_VERSION,
        capabilities=frozenset({"authored_answer", "canonical_schema", "canonical_hash"}),
        schema_factory=work_result_schema,
        hash_factory=work_result_schema_sha256,
    ),
)


def is_decision_family_name(value: object) -> bool:
    """Return whether *value* names a family in the canonical catalog."""
    return isinstance(value, str) and any(
        contract.family == value for contract in DECISION_FAMILY_CATALOG
    )


def decision_answer_schema(
    family: DecisionFamilyName,
    *,
    supplied_paths: tuple[str, ...] | None = None,
    correction_phase: CorrectionPhase | None = None,
    correction_scope_aliases: tuple[str, ...] | None = None,
) -> tuple[str, int, str, dict[str, Any]]:
    """Resolve schema identity through the immutable family catalog."""
    contract = next(item for item in DECISION_FAMILY_CATALOG if item.family == family)
    if family == "discovery_brief":
        return (
            contract.schema_id,
            contract.version,
            discovery_brief_schema_sha256(supplied_paths),
            discovery_brief_schema(supplied_paths),
        )
    if family == "correction_decision":
        return (
            contract.schema_id,
            contract.version,
            correction_decision_schema_sha256(
                correction_phase, scope_item_aliases=correction_scope_aliases
            ),
            correction_decision_schema(
                correction_phase, scope_item_aliases=correction_scope_aliases
            ),
        )
    return (
        contract.schema_id,
        contract.version,
        contract.hash_factory(),
        contract.schema_factory(),
    )


__all__ = [
    "BATCH_DECISION_SCHEMA_ID",
    "BATCH_DECISION_SCHEMA_VERSION",
    "Batch",
    "BatchDecision",
    "BatchKey",
    "BatchRefinement",
    "Blocker",
    "CheckChoice",
    "CorrectionDecision",
    "CORRECTION_DECISION_SCHEMA_ID",
    "CORRECTION_DECISION_SCHEMA_VERSION",
    "DECISION_FAMILY_CATALOG",
    "DECISION_PLAN_SCHEMA_ID",
    "DECISION_PLAN_SCHEMA_VERSION",
    "DecisionFamilyContract",
    "DecisionFamilyName",
    "DecisionModel",
    "DISCOVERY_BRIEF_SCHEMA_ID",
    "DISCOVERY_BRIEF_SCHEMA_VERSION",
    "DiscoveryBrief",
    "EvidenceAlias",
    "Finding",
    "ImplementationPlan",
    "ObligationAlias",
    "ScopeItemAlias",
    "PlanAmendment",
    "ReplacePlanCorrectionDecision",
    "ReliablePlanCheckDecision",
    "RequirementAlias",
    "VERIFICATION_DECISION_SCHEMA_ID",
    "VERIFICATION_DECISION_SCHEMA_VERSION",
    "WORK_RESULT_SCHEMA_ID",
    "WORK_RESULT_SCHEMA_VERSION",
    "VerificationDecision",
    "WorkResult",
    "batch_decision_schema",
    "batch_decision_schema_sha256",
    "correction_decision_schema",
    "correction_decision_schema_sha256",
    "decision_answer_schema",
    "is_decision_family_name",
    "decision_plan_schema",
    "decision_plan_schema_sha256",
    "discovery_brief_schema",
    "discovery_brief_schema_sha256",
    "reliable_plan_check_decision_tool_schema",
    "require_non_whitespace",
    "verification_decision_schema",
    "verification_decision_schema_sha256",
    "work_result_schema",
    "work_result_schema_sha256",
]
