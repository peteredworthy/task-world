"""Shared typed authority and evidence mechanics for decision families."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, Protocol, TypeAlias, cast

from pydantic import Field, StrictInt, field_validator, model_validator

from orchestrator.config import RequiredBatchCommandPolicy
from orchestrator.graph.command_bindings import check_command_invocation
from orchestrator.graph.boundary_types import validate_callback_json
from orchestrator.graph.contracts import (
    DEFAULT_NODE_CONTRACTS,
    NodeContract,
    binding_policy_for_edge,
    input_port_contract,
    validate_edge_payload,
    validate_node_payload,
)
from orchestrator.graph.decision_contracts import (
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    DecisionModel,
    CheckChoice,
    ImplementationPlan,
    PlanAmendment,
    require_non_whitespace,
)
from orchestrator.graph.models import (
    CandidateRecord,
    DecisionAnswerRecord,
    GapClassificationRecord,
    RequirementRecord,
    RoutineSnapshotRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
    record_selector_matches,
)
from orchestrator.graph.projection_collections import (
    FrozenJsonValue,
    FrozenMap,
    freeze_json,
    thaw_json,
)
from orchestrator.graph.projection_queries import (
    edges_view,
    edge_by_id,
    input_bindings_for_node_view,
    leases_view,
    node_payload_view,
    output_record_payload_view,
    output_record_payloads_by_type_view,
    output_record_payloads_view,
    routine_snapshot_dynamic_feature_view,
)
from orchestrator.graph.projections import GraphProjection


_DecisionModel = DecisionModel
_require_non_whitespace = require_non_whitespace
DECISION_COMPILER_CONTRACT_VERSION = 1


class DecisionContractResolutionError(ValueError):
    """Raised when claimed decision authority cannot be resolved exactly."""


def previous_horizon_report_for_failed_batch(
    projection: GraphProjection,
    failed_report: VerificationReportRecord,
    plan: ImplementationPlan,
    horizon: int,
) -> VerificationReportRecord | None:
    """Recover the original current-batch producer's exact predecessor binding."""
    if horizon == 1:
        return None
    records = output_record_payloads_view(projection)
    seen: set[str] = set()
    report = failed_report
    while report.record_id not in seen:
        seen.add(report.record_id)
        candidate = records.get(report.candidate_id)
        if not isinstance(candidate, CandidateRecord):
            break
        worker = node_payload_view(projection, candidate.producer_node_id) or {}
        if worker.get("semantic_stage") == "corrective_work":
            prior = records.get(worker.get("failed_verification_record_id"))
            if not isinstance(prior, VerificationReportRecord):
                break
            report = prior
            continue
        decisions = [
            record
            for record in records.values()
            if isinstance(record, DecisionAnswerRecord)
            and record.value.consequence_patch_id == worker.get("patch_id")
        ]
        if len(decisions) != 1:
            break
        binding = input_bindings_for_node_view(projection, decisions[0].producer_node_id).get(
            "verification_report"
        )
        if binding is None or len(binding.record_ids) != 1:
            break
        prior = records.get(binding.record_ids[0])
        producer = (
            node_payload_view(projection, prior.producer_node_id)
            if isinstance(prior, VerificationReportRecord)
            else None
        )
        if (
            isinstance(prior, VerificationReportRecord)
            and prior.outcome == "passed"
            and prior.record_id in decisions[0].value.bound_input_record_ids
            and producer is not None
            and producer.get("planning_horizon") == horizon - 1
            and producer.get("declared_batch_id") == plan.batches[horizon - 2].key
        ):
            return prior
        break
    raise DecisionContractResolutionError(
        "failed batch amendment lacks its exact previous passing horizon authority"
    )


def verified_amendment_rework_failure(
    projection: GraphProjection, node_id: str
) -> VerificationReportRecord | None:
    """Prove controller-built, independently verified same-batch rework authority."""
    node = node_payload_view(projection, node_id) or {}
    if node.get("semantic_stage") != "successor_planning" or node.get("role") != "planner":
        return None
    bindings = input_bindings_for_node_view(projection, node_id)
    failed_binding = bindings.get("verification_evidence")
    plan_binding = bindings.get("semantic_artifact")
    passed_binding = bindings.get("plan_verification_report")
    if any(
        binding is None or len(binding.record_ids) != 1
        for binding in (failed_binding, plan_binding, passed_binding)
    ):
        return None
    assert failed_binding is not None and plan_binding is not None and passed_binding is not None
    records = output_record_payloads_view(projection)
    failed = records.get(failed_binding.record_ids[0])
    plan = records.get(plan_binding.record_ids[0])
    passed = records.get(passed_binding.record_ids[0])
    if (
        not isinstance(failed, VerificationReportRecord)
        or failed.outcome != "failed"
        or not isinstance(plan, SemanticArtifactRecord)
        or not isinstance(passed, VerificationReportRecord)
        or passed.outcome != "passed"
    ):
        return None
    if (
        node.get("recovery_of_record_id") != failed.record_id
        or node.get("recovery_of_node_id") != failed.producer_node_id
        or node.get("recovery_reason") != "failed_verification"
        or node.get("failed_candidate_id") != failed.candidate_id
        or node.get("accepted_plan_amendment_record_id") != plan.record_id
        or plan.value.schema_id != DECISION_PLAN_SCHEMA_ID
        or plan.value.schema_version != DECISION_PLAN_SCHEMA_VERSION
        or plan.value.semantic_role != "implementation_plan"
        or plan.value.authority_status != "accepted"
        or plan.value.supersedes_record_id is None
        or plan.value.provenance.get("source") != "controller_correction_compiler"
        or not {failed.record_id, plan.value.supersedes_record_id}.issubset(
            plan.value.source_record_ids
        )
        or not verification_report_directly_binds_candidate(projection, passed, plan.record_id)
        or (node_payload_view(projection, passed.producer_node_id) or {}).get("semantic_stage")
        != "plan_verification"
    ):
        return None
    decisions = [
        record
        for record in records.values()
        if isinstance(record, DecisionAnswerRecord)
        and record.producer_node_id == plan.producer_node_id
        and record.value.family == "correction_decision"
        and record.value.answer.get("disposition") == "plan_revision"
        and record.value.consequence_patch_id == node.get("patch_id")
        and failed.record_id in record.value.bound_input_record_ids
    ]
    if len(decisions) != 1:
        return None
    original = records.get(plan.value.supersedes_record_id)
    if not isinstance(original, SemanticArtifactRecord) or not any(
        isinstance(report, VerificationReportRecord)
        and report.outcome == "passed"
        and report.record_id in plan.value.source_record_ids
        and verification_report_directly_binds_candidate(projection, report, original.record_id)
        and (node_payload_view(projection, report.producer_node_id) or {}).get("semantic_stage")
        == "plan_verification"
        for report in records.values()
    ):
        return None
    candidate = records.get(failed.candidate_id)
    verifier = node_payload_view(projection, failed.producer_node_id) or {}
    if not isinstance(candidate, CandidateRecord):
        return None
    worker = node_payload_view(projection, candidate.producer_node_id) or {}
    if (
        verifier.get("declared_batch_id") != node.get("scope")
        or verifier.get("planning_horizon") != node.get("planning_horizon")
        or worker.get("declared_batch_id") != node.get("scope")
        or worker.get("planning_horizon") != node.get("planning_horizon")
        or not isinstance(worker.get("task_region_id"), str)
        or worker.get("task_region_id") != verifier.get("task_region_id")
    ):
        return None
    if any(
        lease.state == "active"
        and isinstance(lease.node_id, str)
        and (node_payload_view(projection, lease.node_id) or {}).get("task_region_id")
        == worker.get("task_region_id")
        for lease in leases_view(projection).values()
    ):
        return None
    return failed


DecisionAnswerFamily: TypeAlias = Literal[
    "discovery_brief",
    "implementation_plan",
    "batch_decision",
    "correction_decision",
    "verification_decision",
    "work_result",
]


class DecisionApplicability(_DecisionModel):
    """Trusted answer family selected from graph contract and frozen snapshot."""

    interaction_contract: Literal["decision-v1"]
    family: DecisionAnswerFamily
    output_port: Literal["decision", "semantic_artifact"]
    routine_snapshot_record_id: str = Field(min_length=1)

    @field_validator("routine_snapshot_record_id")
    @classmethod
    def snapshot_identity_is_substantive(cls, value: str) -> str:
        return _require_non_whitespace(value, "routine_snapshot_record_id")


class DecisionBoundInput(_DecisionModel):
    """One exact record/version binding frozen into a decision request."""

    port: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    record_type: str = Field(min_length=1)
    schema_name: str = Field(min_length=1, alias="schema")
    schema_version: Annotated[StrictInt, Field(ge=1)] | None
    record_position: StrictInt = Field(ge=0)
    bound_at_position: StrictInt = Field(ge=0)

    @field_validator("port", "record_id", "record_type", "schema_name")
    @classmethod
    def binding_identity_is_substantive(cls, value: str, info: Any) -> str:
        return _require_non_whitespace(value, info.field_name)

    @model_validator(mode="after")
    def record_precedes_binding(self) -> "DecisionBoundInput":
        if self.record_position > self.bound_at_position:
            raise ValueError("bound input record position cannot follow its binding")
        return self


class DecisionCompilation(_DecisionModel):
    patch_id: str
    base_graph_position: StrictInt = Field(ge=0)
    ops: tuple[dict[str, Any], ...]
    decision_record: DecisionAnswerRecord
    gap_records: tuple[GapClassificationRecord, ...] = ()
    semantic_records: tuple[SemanticArtifactRecord, ...] = ()
    bound_inputs: tuple[DecisionBoundInput, ...]
    read_set: tuple[str, ...]
    disposition: Literal[
        "discovery_brief",
        "verification_decision",
        "proceed",
        "revise_plan",
        "blocked",
        "no_gap",
        "corrective_work",
        "plan_revision",
        "replace_plan",
        "escalate",
    ] = "proceed"
    completion_state: Literal["completed", "failed"] = "completed"
    failure_reason: str | None = None
    verification_record: VerificationReportRecord | None = None

    @field_validator(
        "ops", "gap_records", "semantic_records", "bound_inputs", "read_set", mode="before"
    )
    @classmethod
    def freeze_compilation_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    @property
    def output_records(
        self,
    ) -> tuple[
        DecisionAnswerRecord
        | GapClassificationRecord
        | SemanticArtifactRecord
        | VerificationReportRecord,
        ...,
    ]:
        return (
            self.decision_record,
            *self.gap_records,
            *self.semantic_records,
            *((self.verification_record,) if self.verification_record is not None else ()),
        )


def bound_input(
    projection: GraphProjection,
    *,
    node_id: str,
    port: str,
    record_id: str,
) -> DecisionBoundInput:
    binding = input_bindings_for_node_view(projection, node_id).get(port)
    record = output_record_payload_view(projection, record_id)
    positions = binding.record_bound_positions if binding is not None else None
    if (
        binding is None
        or record is None
        or record_id not in binding.record_ids
        or positions is None
        or record_id not in positions
        or record.graph_position is None
    ):
        raise DecisionContractResolutionError(
            f"decision input {port!r} is not bound to exact durable record {record_id!r}"
        )
    return DecisionBoundInput(
        port=port,
        record_id=record_id,
        record_type=cast(str, record.record_type),
        schema=record.schema_,
        schema_version=record.schema_version,
        record_position=record.graph_position,
        bound_at_position=binding.bound_at_position,
    )


def bound_decision_read_set(
    projection: GraphProjection,
    node_id: str,
    bound_inputs: tuple[DecisionBoundInput, ...],
) -> tuple[str, ...]:
    """Bind record and domain identities used by decision authority events."""
    authority = [node_id, *(item.record_id for item in bound_inputs)]
    for item in bound_inputs:
        record = output_record_payload_view(projection, item.record_id)
        if isinstance(record, RequirementRecord):
            authority.extend(
                value
                for value in (record.value.id, record.value.version, record.producer_node_id)
                if value is not None
            )
    return tuple(dict.fromkeys(authority))


def bound_requirement_rows(
    projection: GraphProjection,
    node_id: str,
) -> list[tuple[str, RequirementRecord, str]]:
    bindings = input_bindings_for_node_view(projection, node_id)

    def requirement_port_order(item: tuple[str, object]) -> tuple[int, str]:
        port = item[0]
        suffix = port.removeprefix("requirement_")
        return (int(suffix), port) if suffix.isdigit() else (2**31 - 1, port)

    rows: list[tuple[str, RequirementRecord, str]] = []
    for port, binding in sorted(bindings.items(), key=requirement_port_order):
        if not port.startswith("requirement_"):
            continue
        if len(binding.record_ids) != 1:
            raise DecisionContractResolutionError(
                f"decision requirement input {port!r} must bind one exact record"
            )
        record_id = binding.record_ids[0]
        record = output_record_payload_view(projection, record_id)
        if not isinstance(record, RequirementRecord):
            raise DecisionContractResolutionError("bound requirement has invalid record type")
        rows.append((port, record, record_id))
    return rows


def plan_requirement_authority(
    plan_record: SemanticArtifactRecord,
    records: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Recover the plan's frozen global aliases and exact source records."""
    requirement_ids = list(plan_record.value.requirement_ids)
    if not requirement_ids or len(requirement_ids) != len(set(requirement_ids)):
        raise DecisionContractResolutionError(
            "bound decision plan requirement authority is malformed"
        )
    source_by_requirement: dict[str, str] = {}
    for record_id in plan_record.value.source_record_ids:
        record = records.get(record_id)
        if not isinstance(record, RequirementRecord):
            continue
        requirement_id = record.value.id
        if requirement_id in source_by_requirement:
            raise DecisionContractResolutionError(
                "bound decision plan requirement authority is ambiguous"
            )
        source_by_requirement[requirement_id] = record_id
    missing = [item for item in requirement_ids if item not in source_by_requirement]
    if missing:
        raise DecisionContractResolutionError(
            "bound decision plan requirement authority is incomplete"
        )
    aliases = {
        f"r{index}": requirement_id for index, requirement_id in enumerate(requirement_ids, start=1)
    }
    return aliases, {
        alias: source_by_requirement[requirement_id] for alias, requirement_id in aliases.items()
    }


def verification_report_directly_binds_candidate(
    projection: GraphProjection,
    report: VerificationReportRecord,
    candidate_record_id: str,
) -> bool:
    """Return whether a report directly judged one exact candidate."""
    binding = input_bindings_for_node_view(projection, report.producer_node_id).get(
        "semantic_artifact"
    )
    return (
        binding is not None
        and binding.record_ids == [candidate_record_id]
        and report.candidate_id == candidate_record_id
        and report.candidate_record_id == candidate_record_id
        and report.candidate_record_ids == [candidate_record_id]
    )


class PlanAmendmentContext(Protocol):
    """Typed common authority required to validate a bounded plan amendment."""

    maximum_batches: int
    planning_horizon: int
    plan_requirement_aliases: FrozenMap[str, str]
    hidden_oracle_available: bool


def plan_amendment_policy(
    context: PlanAmendmentContext, plan: ImplementationPlan
) -> dict[str, Any]:
    """Expose the compiler's conservative rules alongside the exact authored baseline."""
    return {
        "operation": "conservative_amendment",
        "existing_batch_keys": [batch.key for batch in plan.batches],
        "refinable_batch_keys": [
            batch.key for batch in plan.batches[context.planning_horizon - 1 :]
        ],
        "additional_batch_keys_must_be_new": True,
        "list_fields_are_additions_only": ["acceptance", "checks", "review_points", "depends_on"],
        "omit_existing_list_entries": True,
        "scope_may_only_narrow": True,
        "existing_requirement_aliases_are_immutable": True,
        "completed_prefix_is_immutable": True,
        "maximum_batches": context.maximum_batches,
        "available_additional_batches": context.maximum_batches - len(plan.batches),
        "dependencies_must_precede_their_batch": True,
        "independent_plan_verification_required": True,
    }


def required_batch_commands_view(projection: GraphProjection) -> FrozenMap[str, str]:
    """Read only the generic policy frozen in this run's routine snapshot."""
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    if "required_batch_commands" not in dynamic:
        return FrozenMap()
    policy = RequiredBatchCommandPolicy.model_validate(
        {"required_batch_commands": dynamic["required_batch_commands"]}
    )
    return FrozenMap(policy.normalized_commands)


def validate_required_batch_checks(
    batch_key: str,
    checks: Sequence[CheckChoice],
    *,
    required_batch_commands: Mapping[str, str],
    hidden_oracle_command: str | None = None,
) -> None:
    """Require the governed invocation itself, including shell/argv semantics."""
    required = required_batch_commands.get(batch_key)
    if required is None:
        return
    expected = check_command_invocation({"cmd": required})
    if expected is None:
        raise ValueError(f"batch {batch_key!r} required check command is not executable")
    for check in checks:
        definition = check.command_definition
        if definition is None and check.command_binding == "dynamic_feature_hidden_oracle":
            definition = {"cmd": hidden_oracle_command}
        if definition is not None and check_command_invocation(definition) == expected:
            return
    raise ValueError(
        f"batch {batch_key!r} must declare the exact required executable check: {required}"
    )


def validate_plan_required_commands(
    plan: ImplementationPlan,
    *,
    required_batch_commands: Mapping[str, str],
    hidden_oracle_command: str | None = None,
) -> None:
    """Apply per-key obligations without treating the command catalog as exhaustive."""
    for batch in plan.batches:
        validate_required_batch_checks(
            batch.key,
            batch.checks,
            required_batch_commands=required_batch_commands,
            hidden_oracle_command=hidden_oracle_command,
        )


def validate_plan_bounds(
    plan: ImplementationPlan,
    *,
    requirement_aliases: set[str],
    maximum_batches: int,
    hidden_oracle_available: bool,
) -> None:
    """Validate frozen authority for an initial proposal or its full replacement."""
    selected = {alias for batch in plan.batches for alias in batch.requirements}
    unknown = sorted(selected - requirement_aliases)
    if unknown:
        raise ValueError(
            f"implementation plan contains unknown requirement aliases: {unknown}; valid requirement aliases: {sorted(requirement_aliases)}"
        )
    missing = sorted(requirement_aliases - selected)
    if missing:
        raise ValueError(f"implementation plan omits bound requirement aliases: {missing}")
    if len(plan.batches) > maximum_batches:
        raise ValueError(
            "implementation plan exceeds frozen planning horizon: "
            f"{len(plan.batches)} > {maximum_batches}"
        )
    if not hidden_oracle_available and any(
        check.command_binding == "dynamic_feature_hidden_oracle"
        for batch in plan.batches
        for check in batch.checks
    ):
        raise ValueError("implementation plan selected an unavailable check binding")


def apply_plan_amendment(
    context: PlanAmendmentContext,
    amendment: PlanAmendment,
    *,
    original: ImplementationPlan,
) -> ImplementationPlan:
    """Construct the full conservative prospective plan from one narrow proposal."""
    batches = list(original.batches)
    key_indexes = {batch.key: index for index, batch in enumerate(batches)}
    authorized_scope = {path for batch in batches for path in batch.scope}
    aliases = set(context.plan_requirement_aliases)

    if len(batches) + len(amendment.additional_batches) > context.maximum_batches:
        raise ValueError("plan amendment exceeds frozen dynamic-feature patch budget")

    def append_only(existing: list[Any], additions: list[Any], field_name: str) -> list[Any]:
        repeated = [item for item in additions if item in existing]
        if repeated:
            raise ValueError(f"plan amendment {field_name} must contain additions only")
        return [*existing, *additions]

    for refinement in amendment.refinements:
        index = key_indexes.get(refinement.batch)
        if index is None:
            raise ValueError(f"plan amendment targets unknown batch {refinement.batch!r}")
        if index < context.planning_horizon - 1:
            raise ValueError("plan amendment cannot refine the accepted prefix")
        current = batches[index]
        if refinement.scope is not None and not set(refinement.scope).issubset(current.scope):
            raise ValueError("plan amendment refinement scope exceeds previously authorized scope")
        refined_scope = (
            [path for path in current.scope if path in refinement.scope]
            if refinement.scope is not None
            else current.scope
        )
        batches[index] = current.model_copy(
            update={
                "objective": refinement.objective or current.objective,
                "scope": refined_scope,
                "acceptance": append_only(
                    list(current.acceptance), refinement.acceptance, "acceptance"
                ),
                "checks": append_only(list(current.checks), refinement.checks, "checks"),
                "review_points": append_only(
                    list(current.review_points), refinement.review_points, "review points"
                ),
                "depends_on": append_only(
                    list(current.depends_on), refinement.depends_on, "dependencies"
                ),
            }
        )

    for additional in amendment.additional_batches:
        if additional.key in key_indexes:
            raise ValueError(f"plan amendment cannot replace existing batch {additional.key!r}")
        unknown_requirements = sorted(set(additional.requirements) - aliases)
        if unknown_requirements:
            raise ValueError(
                f"plan amendment contains unknown requirement aliases: {unknown_requirements}; valid requirement aliases: {sorted(aliases)}"
            )
        if not set(additional.scope).issubset(authorized_scope):
            raise ValueError("plan amendment additional batch exceeds authorized scope")
        key_indexes[additional.key] = len(batches)
        batches.append(additional)

    if not context.hidden_oracle_available and any(
        check.command_binding == "dynamic_feature_hidden_oracle"
        for batch in batches
        for check in batch.checks
    ):
        raise ValueError("plan amendment selected an unavailable check binding")

    prospective = ImplementationPlan(summary=original.summary, batches=batches)
    if prospective == original:
        raise ValueError("plan amendment does not change the accepted plan")
    final_indexes = {batch.key: index for index, batch in enumerate(prospective.batches)}
    for index, batch in enumerate(prospective.batches):
        forward = [
            dependency for dependency in batch.depends_on if final_indexes[dependency] >= index
        ]
        if forward:
            raise ValueError(
                f"plan amendment dependencies must precede batch {batch.key!r}: {forward}"
            )
    return prospective


def canonical_decision_answer_hash(answer: Mapping[str, Any]) -> str:
    """Hash the exact canonical authored outputs carried by a staged answer."""
    if type(answer) is FrozenMap:
        frozen = cast(FrozenMap[str, FrozenJsonValue], answer)
    else:
        frozen_value = freeze_json(dict(answer))
        if type(frozen_value) is not FrozenMap:
            raise ValueError("decision answer must be a JSON object")
        frozen = cast(FrozenMap[str, FrozenJsonValue], frozen_value)
    thawed = thaw_json(frozen)
    if not isinstance(thawed, dict):
        raise ValueError("decision answer must be a JSON object")
    validate_callback_json(thawed)
    encoded = json.dumps(thawed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _decision_answer_target(
    kind: str,
    role: str | None,
    stage: object,
) -> tuple[DecisionAnswerFamily, Literal["decision", "semantic_artifact"]] | None:
    if kind == "planner" and role == "planner" and stage == "initial_planning":
        return "discovery_brief", "decision"
    if kind == "worker" and role == "discovery" and stage == "discovery":
        return "implementation_plan", "semantic_artifact"
    if kind == "planner" and role == "planner" and stage == "successor_planning":
        return "batch_decision", "decision"
    if kind == "planner" and role == "gap_planner" and stage == "gap_planning":
        return "correction_decision", "decision"
    if (
        kind == "worker"
        and role in {"implementer", "fixer"}
        and stage in {"effectful_batch", "corrective_work"}
    ):
        return "work_result", "decision"
    if (
        kind == "verifier"
        and role == "verifier"
        and stage in {"plan_verification", "effectful_batch", "corrective_work", "final_audit"}
    ):
        return "verification_decision", "decision"
    return None


def _contract_explicitly_allows_role(
    contract_roles: frozenset[str] | None,
    role: str | None,
) -> bool:
    return contract_roles is None or (role is not None and role in contract_roles)


def _concrete_port_is_declared(
    node: dict[str, Any],
    *,
    field_name: Literal["inputs", "outputs"],
    node_id: str,
    port: str,
    direction: Literal["input", "output"],
    required: bool | None,
    require_graph_record_layer: bool = False,
) -> bool:
    raw_ports = node.get(field_name)
    if not isinstance(raw_ports, list):
        return False
    matches: list[dict[str, Any]] = []
    for raw_port in cast(list[Any], raw_ports):
        if not isinstance(raw_port, dict):
            continue
        typed_port = cast(dict[str, Any], raw_port)
        if typed_port.get("port") == port:
            matches.append(typed_port)
    if len(matches) != 1:
        return False
    declaration = matches[0]
    if (
        declaration.get("direction") != direction
        or declaration.get("schema") != "RoutineSnapshot"
        or declaration.get("node_id") not in {None, node_id}
    ):
        return False
    if required is not None and declaration.get("required") is not required:
        return False
    if require_graph_record_layer:
        layers = declaration.get("record_layers")
        if not isinstance(layers, list) or "graph_record" not in layers:
            return False
    return True


def _canonical_node_contract(
    node: dict[str, Any],
    *,
    expected_handler: Literal["agent", "controller"],
) -> NodeContract | None:
    kind = node.get("kind")
    role = node.get("role")
    if not isinstance(kind, str) or not isinstance(role, str):
        return None
    contract = DEFAULT_NODE_CONTRACTS.contract_for(kind, role)
    if (
        contract is None
        or contract.contract_version != 1
        or contract.handler_type != expected_handler
        or not _contract_explicitly_allows_role(contract.roles, role)
        or validate_node_payload(node) is not None
    ):
        return None
    return contract


def _resolve_bound_interaction_contract(
    projection: GraphProjection,
    node_id: str,
) -> tuple[Literal["decision-v1"] | None, str] | None:
    """Resolve frozen interaction selection through one exact binding authority."""
    binding = input_bindings_for_node_view(projection, node_id).get("routine_snapshot")
    if binding is None:
        return None
    if binding.to_node_id != node_id or binding.to_port != "routine_snapshot":
        raise DecisionContractResolutionError("routine snapshot binding target is inconsistent")

    target = node_payload_view(projection, node_id)
    target_contract = (
        _canonical_node_contract(target, expected_handler="agent") if target is not None else None
    )
    target_port_contract = (
        input_port_contract(target_contract, "routine_snapshot")
        if target_contract is not None
        else None
    )
    if (
        target is None
        or target_contract is None
        or target_port_contract is None
        or not target_port_contract.required
        or target_port_contract.cardinality != "one"
        or not _concrete_port_is_declared(
            target,
            field_name="inputs",
            node_id=node_id,
            port="routine_snapshot",
            direction="input",
            required=True,
        )
    ):
        raise DecisionContractResolutionError(
            "decision target does not declare its canonical routine snapshot input"
        )
    record_ids = list(binding.record_ids)
    if len(record_ids) != 1:
        raise DecisionContractResolutionError(
            "decision applicability requires one exact routine snapshot record"
        )
    bound_positions = binding.record_bound_positions
    if bound_positions is None or set(bound_positions) != set(record_ids):
        raise DecisionContractResolutionError(
            "routine snapshot binding requires exact record positions"
        )

    record_id = record_ids[0]
    record = output_record_payload_view(projection, record_id)
    if not isinstance(record, RoutineSnapshotRecord):
        raise DecisionContractResolutionError(
            "routine snapshot binding does not reference a routine snapshot record"
        )
    if (
        record.record_id != record_id
        or record.record_kind != "graph_record"
        or record.record_type != "routine_snapshot"
        or record.schema_ != "RoutineSnapshot"
        or record.schema_version is not None
    ):
        raise DecisionContractResolutionError(
            "routine snapshot record identity or schema contract is inconsistent"
        )
    record_bound_position = bound_positions[record_id]
    pre_store_authority = (
        record.graph_position is None
        and record_bound_position == -1
        and binding.bound_at_position == 0
    )
    durable_authority = (
        record.graph_position is not None
        and record.graph_position >= 0
        and record_bound_position >= 0
        and binding.bound_at_position >= 0
        and record.graph_position <= record_bound_position
        and record_bound_position == binding.bound_at_position
    )
    if not (pre_store_authority or durable_authority):
        raise DecisionContractResolutionError(
            "routine snapshot bound position is inconsistent with record and binding positions"
        )

    edge = edge_by_id(projection, binding.edge_id or "")
    producer = node_payload_view(projection, record.producer_node_id)
    expected_producer_contract = DEFAULT_NODE_CONTRACTS.contract_for(
        "routine_snapshot", "routine_snapshot"
    )
    producer_kind = producer.get("kind") if producer is not None else None
    producer_role = producer.get("role") if producer is not None else None
    typed_producer_kind = producer_kind if isinstance(producer_kind, str) else None
    typed_producer_role = producer_role if isinstance(producer_role, str) else None
    producer_contract = (
        _canonical_node_contract(producer, expected_handler="controller")
        if producer is not None
        else None
    )
    edge_payload = edge.model_dump(mode="json", exclude_none=True) if edge is not None else None
    edge_contract_error = (
        validate_edge_payload(
            edge_payload,
            source_kind=typed_producer_kind or "",
            source_role=typed_producer_role,
            target_kind=cast(str, target.get("kind")),
            target_role=cast(str, target.get("role")),
        )
        if edge_payload is not None
        else "missing edge"
    )
    if (
        edge is None
        or edge_payload is None
        or edge_contract_error is not None
        or not edge.required
        or edge.dependency_type != "input_binding"
        or edge.to_node_id != node_id
        or edge.to_port != "routine_snapshot"
        or edge.from_node_id != record.producer_node_id
        or edge.from_port not in {"snapshot", "routine_snapshot"}
        or edge.from_port != record.port
        or expected_producer_contract is None
        or producer_contract is not expected_producer_contract
        or not _contract_explicitly_allows_role(
            expected_producer_contract.roles, typed_producer_role
        )
        or expected_producer_contract.handler_type != "controller"
        or producer is None
        or not _concrete_port_is_declared(
            producer,
            field_name="outputs",
            node_id=record.producer_node_id,
            port=record.port,
            direction="output",
            required=None,
            require_graph_record_layer=True,
        )
    ):
        raise DecisionContractResolutionError("routine snapshot binding authority is inconsistent")

    selector = edge.accepted_record_selector
    if not isinstance(selector, dict):
        raise DecisionContractResolutionError(
            "routine snapshot binding requires an accepted record selector"
        )
    record_payload = record.model_dump(mode="json", by_alias=True)
    try:
        selector_matches = record_selector_matches(selector, record_payload)
    except ValueError as exc:
        raise DecisionContractResolutionError(
            "routine snapshot accepted record selector is invalid"
        ) from exc
    if not selector_matches:
        raise DecisionContractResolutionError(
            "routine snapshot accepted record selector does not match the bound record"
        )

    edge_policy = binding_policy_for_edge(edge_payload, target_port_contract)
    binding_policy_payload = dict(edge_payload)
    if binding.binding_policy is None:
        binding_policy_payload.pop("binding_policy", None)
    else:
        binding_policy_payload["binding_policy"] = binding.binding_policy
    binding_policy_error = validate_edge_payload(
        binding_policy_payload,
        source_kind=typed_producer_kind or "",
        source_role=typed_producer_role,
        target_kind=cast(str, target.get("kind")),
        target_role=cast(str, target.get("role")),
    )
    projected_policy = binding_policy_for_edge(binding_policy_payload, target_port_contract)
    if binding_policy_error is not None or projected_policy != edge_policy:
        raise DecisionContractResolutionError(
            "routine snapshot edge and projected binding policies are inconsistent"
        )

    selected = record.value.agent_interaction_contract
    if selected is not None and selected != "decision-v1":
        raise DecisionContractResolutionError(f"unknown agent interaction contract: {selected}")
    return selected, record_id


def resolve_decision_applicability(
    projection: GraphProjection,
    node_id: str,
) -> DecisionApplicability | None:
    """Resolve decision-v1 only from a valid node contract and exact snapshot binding."""
    node = node_payload_view(projection, node_id)
    if node is None:
        return None
    kind = node.get("kind")
    role = node.get("role")
    typed_kind = kind if isinstance(kind, str) else None
    typed_role = role if isinstance(role, str) else None
    registered_contract = (
        DEFAULT_NODE_CONTRACTS.contract_for(typed_kind, typed_role)
        if typed_kind is not None
        else None
    )
    # Shared dispatch/boundary handling also queries deterministic and controller
    # nodes. Their routine snapshots are execution inputs, not agent decisions.
    # Classify by the registered handler and allowed role, leaving generic node
    # validation to its owner. Unknown kinds and invalid agent roles must still
    # reach the fail-closed decision authority checks below.
    if (
        registered_contract is not None
        and registered_contract.contract_version == 1
        and registered_contract.handler_type != "agent"
        and _contract_explicitly_allows_role(registered_contract.roles, typed_role)
    ):
        return None
    stage = node.get("semantic_stage")
    target = (
        _decision_answer_target(typed_kind, typed_role, stage) if typed_kind is not None else None
    )
    contract = _canonical_node_contract(node, expected_handler="agent")
    contract_is_valid = (
        contract is not None
        and contract.contract_version == 1
        and contract.handler_type == "agent"
        and _contract_explicitly_allows_role(contract.roles, typed_role)
        and (port_contract := input_port_contract(contract, "routine_snapshot")) is not None
        and port_contract.required
        and port_contract.cardinality == "one"
        and _concrete_port_is_declared(
            node,
            field_name="inputs",
            node_id=node_id,
            port="routine_snapshot",
            direction="input",
            required=True,
        )
    )

    resolved_binding = _resolve_bound_interaction_contract(projection, node_id)
    if resolved_binding is None:
        snapshots = output_record_payloads_by_type_view(projection, (RoutineSnapshotRecord,))
        claims_decision_v1 = any(
            record.value.agent_interaction_contract == "decision-v1"
            and edge.to_node_id == node_id
            and edge.to_port == "routine_snapshot"
            and edge.from_node_id == record.producer_node_id
            and edge.from_port == record.port
            for record in snapshots.values()
            if isinstance(record, RoutineSnapshotRecord)
            for edge in edges_view(projection).values()
        )
        if not claims_decision_v1:
            return None
        if not contract_is_valid:
            raise DecisionContractResolutionError(
                "decision-capable role is not allowed by its canonical node contract"
            )
        raise DecisionContractResolutionError(
            "decision-capable node requires an exact routine snapshot binding"
        )
    selected, record_id = resolved_binding
    if selected is None:
        return None
    if target is None or not contract_is_valid:
        raise DecisionContractResolutionError(
            "decision-v1 snapshot is bound to an unrecognized role/stage or invalid canonical contract"
        )
    family, port = target
    return DecisionApplicability(
        interaction_contract="decision-v1",
        family=family,
        output_port=port,
        routine_snapshot_record_id=record_id,
    )


def decision_recovery_uses_legacy_contract(
    projection: GraphProjection,
    node_id: str,
) -> bool:
    """Return legacy recovery eligibility without weakening malformed authority."""
    try:
        return resolve_decision_applicability(projection, node_id) is None
    except (TypeError, ValueError):
        return False


__all__ = [
    "required_batch_commands_view",
    "validate_plan_required_commands",
    "validate_required_batch_checks",
    "DecisionAnswerFamily",
    "DecisionApplicability",
    "DecisionBoundInput",
    "DecisionCompilation",
    "DECISION_COMPILER_CONTRACT_VERSION",
    "DecisionContractResolutionError",
    "bound_decision_read_set",
    "bound_input",
    "bound_requirement_rows",
    "plan_requirement_authority",
    "verification_report_directly_binds_candidate",
    "PlanAmendmentContext",
    "apply_plan_amendment",
    "canonical_decision_answer_hash",
    "decision_recovery_uses_legacy_contract",
    "resolve_decision_applicability",
]
