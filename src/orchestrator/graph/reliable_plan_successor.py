"""Exact decision-plan authority shared by ordinary and corrective successors."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from orchestrator.graph.decision_contracts import (
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    ImplementationPlan,
)
from orchestrator.graph.decision_support import (
    DecisionContractResolutionError,
    plan_requirement_authority,
    verification_report_directly_binds_candidate,
)
from orchestrator.graph.models import SemanticArtifactRecord, VerificationReportRecord
from orchestrator.graph.projection_collections import FrozenMap, thaw_json
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import node_payload_view, output_record_payloads_view
from orchestrator.graph.semantic_applicability import accepted_implementation_plan_records
from orchestrator.graph.semantic_artifacts import semantic_artifact_content


def create_decision_successor_ops(
    *,
    projection: GraphProjection,
    plan_record: SemanticArtifactRecord,
    plan_verifier_node_id: str,
    region_id: str,
    node_id: str,
    evidence_source_node_id: str,
    planning_horizon: int,
    create_successor_planner: Callable[[dict[str, Any]], list[dict[str, Any]]],
    scope: str | None = None,
    requirement_ids: list[str] | None = None,
    trusted_requirement_record_ids: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Derive the next batch from the selected plan and pin every authority edge."""
    if (
        plan_record.record_id not in accepted_implementation_plan_records(projection)
        or plan_record.value.schema_id != DECISION_PLAN_SCHEMA_ID
        or plan_record.value.schema_version != DECISION_PLAN_SCHEMA_VERSION
    ):
        raise DecisionContractResolutionError(
            "decision successor requires the exact selected decision plan"
        )
    content = semantic_artifact_content(plan_record)
    plan = ImplementationPlan.model_validate(
        thaw_json(content) if isinstance(content, FrozenMap) else content
    )
    if planning_horizon < 1 or planning_horizon > len(plan.batches):
        raise DecisionContractResolutionError(
            "decision successor horizon is outside its exact selected plan"
        )
    selected = plan.batches[planning_horizon - 1]
    records = output_record_payloads_view(projection)
    aliases, requirement_records = plan_requirement_authority(plan_record, records)
    if any(alias not in aliases for alias in selected.requirements):
        raise DecisionContractResolutionError("next batch contains unknown requirement aliases")
    selected_ids = [aliases[alias] for alias in selected.requirements]
    selected_records = tuple(requirement_records[alias] for alias in selected.requirements)
    if (
        (scope is not None and scope != selected.key)
        or (requirement_ids is not None and requirement_ids != selected_ids)
        or (
            trusted_requirement_record_ids is not None
            and trusted_requirement_record_ids != selected_records
        )
    ):
        raise DecisionContractResolutionError(
            "decision successor requires exact next-batch scope and requirements"
        )
    verifiers = [
        record
        for record in records.values()
        if isinstance(record, VerificationReportRecord)
        and record.producer_node_id == plan_verifier_node_id
        and record.outcome == "passed"
        and verification_report_directly_binds_candidate(projection, record, plan_record.record_id)
        and (node_payload_view(projection, record.producer_node_id) or {}).get("semantic_stage")
        == "plan_verification"
    ]
    if len(verifiers) != 1:
        raise DecisionContractResolutionError(
            "decision successor requires one exact independent plan verifier"
        )
    ops = create_successor_planner(
        {
            "region_id": region_id,
            "node_id": node_id,
            "evidence_source_node_id": evidence_source_node_id,
            "evidence_source_port": "verification_report",
            "planning_horizon": planning_horizon,
            "scope": selected.key,
            "semantic_schema_id": DECISION_PLAN_SCHEMA_ID,
            "semantic_schema_version": DECISION_PLAN_SCHEMA_VERSION,
            "plan_source_node_id": plan_record.producer_node_id,
            "plan_verification_source_node_id": plan_verifier_node_id,
            "requirement_source_node_ids": [
                records[record_id].producer_node_id for record_id in selected_records
            ],
        }
    )
    exact_ids = {
        "semantic_artifact": plan_record.record_id,
        "plan_verification_report": verifiers[0].record_id,
        **{
            f"requirement_{index}": record_id for index, record_id in enumerate(selected_records, 1)
        },
    }
    for op in ops:
        if op.get("op") == "create_node":
            node = op["node"]
            node["reliable_plan_remaining_horizons"] = len(plan.batches) - planning_horizon + 1
        elif op.get("op") == "create_edge" and op.get("to_port") in exact_ids:
            op["accepted_record_selector"]["record_id"] = exact_ids[op["to_port"]]
    return ops
