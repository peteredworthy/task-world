"""Context resolution and compilation for the discovery-brief decision family."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, cast

from pydantic import field_validator

from orchestrator.graph.decision_contracts import (
    DISCOVERY_BRIEF_SCHEMA_ID,
    DISCOVERY_BRIEF_SCHEMA_VERSION,
    DecisionModel,
    DiscoveryBrief,
    discovery_brief_schema_sha256,
)
from orchestrator.graph.decision_support import (
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionBoundInput,
    DecisionCompilation,
    DecisionContractResolutionError,
    bound_input,
    bound_requirement_rows,
    canonical_decision_answer_hash,
    resolve_decision_applicability,
)
from orchestrator.graph.models import (
    DecisionAnswerRecord,
    DecisionAnswerValue,
    RequirementRecord,
    RoutineSnapshotRecord,
)
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.projection_queries import (
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph.projections import GraphProjection


_DecisionModel = DecisionModel


class ResolvedDiscoveryBriefContext(_DecisionModel):
    """Exact protected facts for one initial reliable-plan judgment."""

    node_id: str
    routine_snapshot_record_id: str
    scope_choices: tuple[str, ...]
    requirement_aliases: FrozenMap[str, str]
    requirement_alias_order: tuple[str, ...]
    requirement_record_ids: tuple[str, ...]
    requirement_texts: tuple[str, ...]
    bound_inputs: tuple[DecisionBoundInput, ...]
    feature_spec_path: str | None = None
    feature_spec_content: str | None = None
    hidden_oracle_available: bool = False

    @field_validator("requirement_aliases", mode="before")
    @classmethod
    def freeze_initial_requirement_aliases(cls, value: object) -> FrozenMap[str, str]:
        if isinstance(value, FrozenMap):
            return cast(FrozenMap[str, str], value)
        if not isinstance(value, dict):
            raise ValueError("requirement_aliases must be an object")
        return FrozenMap(cast(dict[str, str], value))

    @field_validator(
        "scope_choices",
        "requirement_alias_order",
        "requirement_record_ids",
        "requirement_texts",
        "bound_inputs",
        mode="before",
    )
    @classmethod
    def freeze_initial_context_sequences(cls, value: object) -> object:
        return tuple(cast(list[object], value)) if isinstance(value, list) else value

    def protected_question_context(self) -> dict[str, Any]:
        evidence: dict[str, Any] = {
            "requirements": [
                {"alias": alias, "text": text}
                for alias, text in zip(
                    self.requirement_alias_order, self.requirement_texts, strict=True
                )
            ],
            "check_policy": {
                "hidden_oracle_available": self.hidden_oracle_available,
                "final_dynamic_acceptance_is_runtime_owned": True,
            },
            "planning_stage_policy": {
                "selected_questions_become_plan_acceptance_obligations": True,
                "question_selection_rule": (
                    "Select only unanswered facts needed to decide a complete, safe and "
                    "feasible implementation plan. Use questions=[] with an explanatory "
                    "rationale when the supplied specification and facts suffice."
                ),
                "implementation_precondition_rule": (
                    "Future baseline capture, output inspection and downstream checks "
                    "belong in ordered implementation steps unless their current facts "
                    "are necessary to decide the plan. Do not manufacture discovery "
                    "questions solely to restate known requirements or future work."
                ),
                "selected_fact_rule": (
                    "An explicitly selected question about current facts must be answered "
                    "during read-only discovery and recorded in the plan summary; a "
                    "promise to inspect later does not answer it."
                ),
            },
        }
        if self.feature_spec_path is not None:
            evidence["feature_spec_path"] = self.feature_spec_path
        if self.feature_spec_content is not None:
            evidence["feature_spec_content"] = self.feature_spec_content
        return {
            "question": (
                "What unresolved discovery questions and constraints must be answered "
                "before producing the implementation plan?"
            ),
            "answer_family": "discovery_brief",
            "scope_choices": list(self.scope_choices),
            "bound_evidence": evidence,
            "source_references": {
                "routine_snapshot_record_id": self.routine_snapshot_record_id,
                "requirement_record_ids": list(self.requirement_record_ids),
            },
        }


def resolve_discovery_brief_context(
    projection: GraphProjection,
    node_id: str,
) -> ResolvedDiscoveryBriefContext:
    """Resolve initial scope and evidence only from exact frozen inputs."""
    applicability = resolve_decision_applicability(projection, node_id)
    if applicability is None or applicability.family != "discovery_brief":
        raise DecisionContractResolutionError("node is not a decision-v1 initial planner")
    node = node_payload_view(projection, node_id) or {}
    if not isinstance(node.get("reliable_plan_skeleton_id"), str):
        raise DecisionContractResolutionError(
            "initial decision requires frozen reliable-plan authority"
        )
    rows = bound_requirement_rows(projection, node_id)
    if not rows:
        raise DecisionContractResolutionError(
            "initial decision requires at least one exact bound requirement"
        )
    aliases = {
        f"r{index}": record.value.id for index, (_port, record, _record_id) in enumerate(rows, 1)
    }
    records = output_record_payloads_view(projection)
    snapshot = records.get(applicability.routine_snapshot_record_id)
    if not isinstance(snapshot, RoutineSnapshotRecord):
        raise DecisionContractResolutionError("initial decision snapshot is unavailable")
    raw_dynamic = snapshot.value.dynamic_feature
    dynamic = (
        thaw_json(raw_dynamic)
        if isinstance(raw_dynamic, FrozenMap)
        else dict(raw_dynamic)
        if isinstance(raw_dynamic, dict)
        else None
    )
    if not isinstance(dynamic, dict):
        raise DecisionContractResolutionError(
            "initial decision requires frozen dynamic-feature inputs"
        )
    feature_spec_path = dynamic.get("feature_spec_path")
    feature_spec_content = dynamic.get("feature_spec_content")
    path = (
        feature_spec_path.strip()
        if isinstance(feature_spec_path, str) and feature_spec_path.strip()
        else None
    )
    content = (
        feature_spec_content.strip()
        if isinstance(feature_spec_content, str) and feature_spec_content.strip()
        else None
    )
    if path is None and content is None:
        raise DecisionContractResolutionError(
            "initial decision requires a supplied feature specification"
        )
    scope_choices = (path,) if path is not None else ()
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
    return ResolvedDiscoveryBriefContext(
        node_id=node_id,
        routine_snapshot_record_id=applicability.routine_snapshot_record_id,
        scope_choices=scope_choices,
        requirement_aliases=FrozenMap(aliases),
        requirement_alias_order=tuple(aliases),
        requirement_record_ids=tuple(row[2] for row in rows),
        requirement_texts=tuple(f"{row[1].value.id}: {row[1].value.text}" for row in rows),
        bound_inputs=tuple(bound_inputs),
        feature_spec_path=path,
        feature_spec_content=content,
        hidden_oracle_available=bool(dynamic.get("hidden_oracle_command")),
    )


def compile_discovery_brief(
    projection: GraphProjection,
    *,
    node_id: str,
    decision_request_id: str,
    base_graph_position: int,
    answer: Mapping[str, Any],
) -> DecisionCompilation:
    """Purely derive the initial discovery and plan-verification topology."""
    resolved = resolve_discovery_brief_context(projection, node_id)
    parsed = DiscoveryBrief.model_validate(dict(answer))
    unknown_paths = sorted(set(parsed.paths_to_inspect) - set(resolved.scope_choices))
    if unknown_paths:
        raise ValueError(
            "discovery brief paths_to_inspect contains paths outside supplied paths: "
            + ", ".join(unknown_paths)
        )
    canonical_answer = parsed.model_dump(mode="json")
    answer_hash = canonical_decision_answer_hash(canonical_answer)
    digest = hashlib.sha256(
        "\x00".join((decision_request_id, node_id, answer_hash)).encode("utf-8")
    ).hexdigest()
    patch_id = f"decision-patch-{digest[:24]}"
    operation_key = f"decision-{digest[:24]}"
    aliases = cast(dict[str, str], dict(resolved.requirement_aliases.object_items()))
    requirement_ids = [aliases[alias] for alias in resolved.requirement_alias_order]
    paths_to_inspect = list(parsed.paths_to_inspect) or list(resolved.scope_choices)
    objective = (
        "Produce the implementation plan after resolving the accepted discovery brief "
        f"for {', '.join(paths_to_inspect) or 'the embedded feature specification'}. "
        f"Rationale: {parsed.rationale}"
    )
    acceptance = [
        f"The implementation plan resolves discovery question: {question}"
        for question in parsed.questions
    ] or [
        "The implementation plan covers every frozen requirement with complete, safe and "
        "feasible implementation steps and substantive validation."
    ]
    rubric = [
        "The plan is grounded in every exact bound requirement and supplied scope.",
        *acceptance,
    ]
    from orchestrator.graph.macros import compile_reliable_plan_region_ops

    ops = compile_reliable_plan_region_ops(
        {
            "operation_key": operation_key,
            "scope": resolved.feature_spec_path or "embedded feature specification",
            "objective": objective,
            "requirement_ids": requirement_ids,
            "dependencies": [],
            "acceptance": acceptance,
            "checks": [],
            "rubric": rubric,
        },
        projection=projection,
        proposed_by_node_id=node_id,
        patch_id=patch_id,
        trusted_requirement_record_ids=resolved.requirement_record_ids,
    )
    record_id = f"decision-answer-{digest[:24]}"
    record = DecisionAnswerRecord(
        record_id=record_id,
        record_kind="graph_record",
        record_type="decision_answer",
        producer_node_id=node_id,
        producer_port="decision",
        port="decision",
        schema="DecisionAnswer",
        schema_version=DISCOVERY_BRIEF_SCHEMA_VERSION,
        value=DecisionAnswerValue(
            interaction_contract="decision-v1",
            family="discovery_brief",
            decision_request_id=decision_request_id,
            answer_schema_id=DISCOVERY_BRIEF_SCHEMA_ID,
            answer_schema_version=DISCOVERY_BRIEF_SCHEMA_VERSION,
            answer_schema_sha256=discovery_brief_schema_sha256(resolved.scope_choices),
            compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
            answer_sha256=answer_hash,
            answer=canonical_answer,
            consequence_patch_id=patch_id,
            bound_input_record_ids=[item.record_id for item in resolved.bound_inputs],
        ),
    )
    records = output_record_payloads_view(projection)
    read_authority = [node_id, *(item.record_id for item in resolved.bound_inputs)]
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
    snapshot = records.get(resolved.routine_snapshot_record_id)
    if snapshot is not None and snapshot.producer_node_id is not None:
        read_authority.append(snapshot.producer_node_id)
    return DecisionCompilation(
        patch_id=patch_id,
        base_graph_position=base_graph_position,
        ops=tuple(ops),
        decision_record=record,
        bound_inputs=resolved.bound_inputs,
        read_set=tuple(dict.fromkeys(read_authority)),
    )


__all__ = [
    "ResolvedDiscoveryBriefContext",
    "compile_discovery_brief",
    "resolve_discovery_brief_context",
]
