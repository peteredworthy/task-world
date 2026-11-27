"""Context resolution and compilation for the implementation-plan family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, cast

from pydantic import Field, StrictInt, field_validator

from orchestrator.graph.decision_contracts import (
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    DecisionModel,
    ImplementationPlan,
    decision_plan_schema,
    decision_plan_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DecisionBoundInput,
    DecisionContractResolutionError,
    bound_input,
    bound_requirement_rows,
    canonical_decision_answer_hash,
    resolve_decision_applicability,
    required_batch_commands_view,
    validate_plan_bounds,
    validate_plan_required_commands,
)
from orchestrator.graph.models import RequirementRecord, SemanticArtifactRecord
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.projection_queries import (
    edges_view,
    node_payload_view,
    output_record_payloads_view,
    routine_snapshot_dynamic_feature_view,
    semantic_schema_declarations_view,
)
from orchestrator.graph.projections import GraphProjection


_DecisionModel = DecisionModel


class ResolvedImplementationPlanContext(_DecisionModel):
    """Exact frozen authority for a read-only discovery plan answer."""

    node_id: str
    routine_snapshot_record_id: str
    declaration_record_id: str
    plan_verifier_node_id: str
    successor_node_id: str
    requirement_aliases: FrozenMap[str, str]
    requirement_alias_order: tuple[str, ...]
    requirement_record_ids: tuple[str, ...]
    requirement_texts: tuple[str, ...]
    bound_inputs: tuple[DecisionBoundInput, ...]
    maximum_batches: StrictInt = Field(ge=1)
    discovery_objective: str
    discovery_obligations: tuple[str, ...]
    hidden_oracle_available: bool = False
    hidden_oracle_command: str | None = None
    required_batch_commands: FrozenMap[str, str] = Field(
        default_factory=lambda: FrozenMap[str, str]({})
    )

    @field_validator("requirement_aliases", "required_batch_commands", mode="before")
    @classmethod
    def freeze_plan_requirement_aliases(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("requirement_aliases must be an object")
        return FrozenMap(cast(dict[str, str], value))

    @field_validator(
        "requirement_alias_order",
        "requirement_record_ids",
        "requirement_texts",
        "bound_inputs",
        "discovery_obligations",
        mode="before",
    )
    @classmethod
    def freeze_plan_context_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    def validate_answer(self, answer: Mapping[str, Any]) -> ImplementationPlan:
        plan = ImplementationPlan.model_validate(dict(answer))
        validate_plan_bounds(
            plan,
            requirement_aliases=set(self.requirement_aliases),
            maximum_batches=self.maximum_batches,
            hidden_oracle_available=self.hidden_oracle_available,
        )
        validate_plan_required_commands(
            plan,
            required_batch_commands=self.required_batch_commands,
            hidden_oracle_command=self.hidden_oracle_command,
        )
        return plan

    def protected_question_context(self) -> dict[str, Any]:
        return {
            "question": "What exact implementation plan should be independently verified?",
            "answer_family": "implementation_plan",
            "discovery_objective": self.discovery_objective,
            "discovery_obligations": list(self.discovery_obligations),
            "planning_stage_policy": {
                "implementation_results_required": False,
                "discovery_fact_rule": (
                    "Answer every supplied discovery obligation now using read-only "
                    "inspection, and record the relevant observed facts and answers in "
                    "the existing plan summary. A promise to inspect during implementation "
                    "does not answer an explicit discovery question about current facts."
                ),
                "implementation_precondition_rule": (
                    "Describe future implementation prerequisites, work and substantive "
                    "validation as ordered batch steps. Do not modify files or run "
                    "downstream implementation checks during read-only discovery."
                ),
                "factual_claims_require_evidence": True,
            },
            "requirements": [
                {"alias": alias, "text": text}
                for alias, text in zip(
                    self.requirement_alias_order,
                    self.requirement_texts,
                    strict=True,
                )
            ],
            "plan_contract": {
                "schema_id": DECISION_PLAN_SCHEMA_ID,
                "schema_version": DECISION_PLAN_SCHEMA_VERSION,
                "schema_sha256": decision_plan_schema_sha256(),
                "maximum_batches": self.maximum_batches,
            },
            "check_policy": {
                "available_bindings": (
                    ["dynamic_feature_hidden_oracle"] if self.hidden_oracle_available else []
                ),
                "explicit_command_definitions_allowed": True,
                "final_dynamic_acceptance_is_runtime_owned": True,
                "required_batch_commands": dict(self.required_batch_commands.object_items()),
                "execution_declaration_rule": (
                    "Declare every task-required executable check in batches[].checks with "
                    "its exact command_definition and arguments, or a binding that resolves "
                    "to that exact invocation. Mentioning a command only in prose, acceptance, "
                    "objective, summary or review_points does not schedule it. A broad binding "
                    "does not substitute for a required command with different arguments."
                ),
            },
            "source_references": {
                "routine_snapshot_record_id": self.routine_snapshot_record_id,
                "declaration_record_id": self.declaration_record_id,
                "requirement_record_ids": list(self.requirement_record_ids),
                "plan_verifier_node_id": self.plan_verifier_node_id,
                "successor_node_id": self.successor_node_id,
            },
        }


class ImplementationPlanCompilation(_DecisionModel):
    patch_id: str
    ops: tuple[dict[str, Any], ...]
    semantic_record: SemanticArtifactRecord
    bound_inputs: tuple[DecisionBoundInput, ...]
    read_set: tuple[str, ...]

    @field_validator("ops", "bound_inputs", "read_set", mode="before")
    @classmethod
    def freeze_plan_compilation_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value


def resolve_implementation_plan_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedImplementationPlanContext:
    """Resolve the built-in discovery plan and its independent verifier handoff."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "implementation_plan":
        raise DecisionContractResolutionError("node is not a decision-v1 discovery worker")
    node = node_payload_view(projection, node_id) or {}
    if (
        node.get("access_mode") != "read_only"
        or node.get("effect_contract") != "read_only_semantic"
        or node.get("semantic_schema_id") != DECISION_PLAN_SCHEMA_ID
        or node.get("semantic_schema_version") != DECISION_PLAN_SCHEMA_VERSION
    ):
        raise DecisionContractResolutionError(
            "decision discovery requires the exact read-only built-in plan contract"
        )
    objective = node.get("objective")
    obligations = node.get("acceptance")
    if (
        not isinstance(objective, str)
        or not objective.strip()
        or not isinstance(obligations, list)
        or not obligations
        or any(
            not isinstance(item, str) or not item.strip() for item in cast(list[Any], obligations)
        )
    ):
        raise DecisionContractResolutionError(
            "decision discovery requires its exact objective and discovery obligations"
        )
    declarations = semantic_schema_declarations_view(projection)
    declaration = declarations.get((DECISION_PLAN_SCHEMA_ID, DECISION_PLAN_SCHEMA_VERSION))
    if declaration is None or thaw_json(declaration.value.json_schema) != decision_plan_schema():
        raise DecisionContractResolutionError(
            "decision discovery built-in plan declaration is unavailable or changed"
        )
    rows = bound_requirement_rows(projection, node_id)
    if not rows:
        raise DecisionContractResolutionError(
            "decision discovery requires at least one exact bound requirement"
        )
    requirement_ids = tuple(row[2] for row in rows)
    aliases = {
        f"r{index}": record.value.id for index, (_port, record, _record_id) in enumerate(rows, 1)
    }

    plan_edges = [
        edge
        for edge in edges_view(projection).values()
        if edge.from_node_id == node_id
        and edge.from_port == "semantic_artifact"
        and edge.to_port == "semantic_artifact"
        and edge.required
    ]
    if len(plan_edges) != 1:
        raise DecisionContractResolutionError(
            "decision discovery plan must feed one independent verifier"
        )
    verifier_edges = [
        edge
        for edge in plan_edges
        if (target := node_payload_view(projection, edge.to_node_id)) is not None
        and target.get("kind") == "verifier"
        and target.get("role") == "verifier"
        and target.get("semantic_stage") == "plan_verification"
    ]
    if len(verifier_edges) != 1:
        raise DecisionContractResolutionError(
            "decision discovery requires one independent verifier"
        )
    verifier_id = verifier_edges[0].to_node_id
    successor_id = node.get("decision_successor_node_id")
    if (
        not isinstance(successor_id, str)
        or not successor_id
        or node_payload_view(projection, successor_id) is not None
    ):
        raise DecisionContractResolutionError(
            "decision discovery successor identity is unavailable or already materialized"
        )
    verifier = node_payload_view(projection, verifier_id) or {}
    if (
        verifier.get("semantic_schema_id") != DECISION_PLAN_SCHEMA_ID
        or verifier.get("semantic_schema_version") != DECISION_PLAN_SCHEMA_VERSION
        or tuple(row[2] for row in bound_requirement_rows(projection, verifier_id))
        != requirement_ids
    ):
        raise DecisionContractResolutionError(
            "independent plan verifier does not bind the exact schema and requirements"
        )
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    maximum_batches = dynamic.get("patch_budget")
    if (
        not isinstance(maximum_batches, int)
        or isinstance(maximum_batches, bool)
        or maximum_batches < 1
    ):
        raise DecisionContractResolutionError("decision discovery has no frozen horizon budget")
    bound_inputs = [
        bound_input(
            projection,
            node_id=node_id,
            port="routine_snapshot",
            record_id=applicability.routine_snapshot_record_id,
        ),
        *[
            bound_input(projection, node_id=node_id, port=port, record_id=record_id)
            for port, _record, record_id in rows
        ],
    ]
    return ResolvedImplementationPlanContext(
        node_id=node_id,
        routine_snapshot_record_id=applicability.routine_snapshot_record_id,
        declaration_record_id=declaration.record_id,
        plan_verifier_node_id=verifier_id,
        successor_node_id=successor_id,
        requirement_aliases=FrozenMap(aliases),
        requirement_alias_order=tuple(aliases),
        requirement_record_ids=requirement_ids,
        requirement_texts=tuple(f"{row[1].value.id}: {row[1].value.text}" for row in rows),
        bound_inputs=tuple(bound_inputs),
        maximum_batches=maximum_batches,
        discovery_objective=objective,
        discovery_obligations=tuple(cast(list[str], obligations)),
        hidden_oracle_available=bool(dynamic.get("hidden_oracle_command")),
        hidden_oracle_command=(
            value
            if isinstance(value := dynamic.get("hidden_oracle_command"), str) and value
            else None
        ),
        required_batch_commands=required_batch_commands_view(projection),
    )


def compile_implementation_plan(
    projection: GraphProjection,
    *,
    node_id: str,
    execution_id: str,
    answer: Mapping[str, Any],
) -> ImplementationPlanCompilation:
    """Validate and assemble one controller-owned discovery plan record."""
    resolved = resolve_implementation_plan_context(projection, node_id)
    plan = resolved.validate_answer(answer)
    aliases = cast(dict[str, str], dict(resolved.requirement_aliases.object_items()))
    alias_order = resolved.requirement_alias_order
    requirement_ids = [aliases[alias] for alias in alias_order]
    requirement_records = dict(zip(alias_order, resolved.requirement_record_ids, strict=True))
    first_batch = plan.batches[0]
    first_requirement_ids = [aliases[alias] for alias in first_batch.requirements]
    first_requirement_record_ids = tuple(
        requirement_records[alias] for alias in first_batch.requirements
    )
    plan_hash = canonical_decision_answer_hash(plan.model_dump(mode="json"))
    patch_id = (
        "decision-plan-successor-"
        + hashlib.sha256(f"{execution_id}\x00{node_id}\x00{plan_hash}".encode("utf-8")).hexdigest()[
            :24
        ]
    )
    from orchestrator.graph.macros import compile_decision_plan_successor_ops

    ops = compile_decision_plan_successor_ops(
        projection=projection,
        proposed_by_node_id=node_id,
        successor_node_id=resolved.successor_node_id,
        verifier_node_id=resolved.plan_verifier_node_id,
        plan_scope=first_batch.key,
        remaining_horizons=len(plan.batches),
        requirement_ids=first_requirement_ids,
        trusted_requirement_record_ids=first_requirement_record_ids,
    )
    record = SemanticArtifactRecord.model_validate(
        {
            "record_id": f"semantic-artifact-{execution_id}-semantic_artifact",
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
                "content": plan.model_dump(mode="json", exclude_none=True),
                "provenance": {
                    "source": "agent_submit",
                    "execution_id": execution_id,
                },
                "source_record_ids": [item.record_id for item in resolved.bound_inputs],
                "requirement_ids": requirement_ids,
                "task_region_id": str(
                    (node_payload_view(projection, node_id) or {}).get("task_region_id") or node_id
                ),
                "validation_status": "validated",
                "authority_status": "accepted",
            },
        }
    )
    read_authority = [
        node_id,
        resolved.declaration_record_id,
        resolved.plan_verifier_node_id,
        resolved.successor_node_id,
        *(item.record_id for item in resolved.bound_inputs),
    ]
    records = output_record_payloads_view(projection)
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
    return ImplementationPlanCompilation(
        patch_id=patch_id,
        ops=tuple(ops),
        semantic_record=record,
        bound_inputs=resolved.bound_inputs,
        read_set=tuple(dict.fromkeys(read_authority)),
    )


__all__ = [
    "ImplementationPlanCompilation",
    "ResolvedImplementationPlanContext",
    "compile_implementation_plan",
    "resolve_implementation_plan_context",
]
