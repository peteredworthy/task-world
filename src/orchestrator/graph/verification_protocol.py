"""Bounded canonical protocol observations for one candidate and plan lineage."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from orchestrator.graph.models import (
    CandidateRecord,
    DecisionAnswerRecord,
    GapClassificationRecord,
    SemanticArtifactRecord,
)
from orchestrator.graph.projection_queries import (
    execution_attempts_view,
    file_state_records_view,
    governance_history_view,
    input_bindings_view,
    lifecycle_intervention_history_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph.projections import GraphProjection


MAX_PROTOCOL_HISTORY_ITEMS = 16
MAX_PROTOCOL_LINEAGE_RECORDS = 512
MAX_PROTOCOL_LINEAGE_NODES = 256


def _digest(value: object) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).hexdigest()
    )


def _classify_amendment_nodes(
    accepted: list[dict[str, Any]], superseding_plans: list[SemanticArtifactRecord]
) -> tuple[set[str], tuple[str, ...]]:
    amendments = {
        row["producer_node_id"]
        for row in accepted
        if row["disposition"] in {"plan_revision", "revise_plan"}
    }
    replacements = {
        row["producer_node_id"] for row in accepted if row["disposition"] == "replace_plan"
    }
    unattributed = tuple(
        sorted(
            record.record_id
            for record in superseding_plans
            if record.producer_node_id not in amendments | replacements
        )
    )
    return amendments, unattributed


def candidate_protocol_history(
    projection: GraphProjection, candidate_record_id: str
) -> dict[str, Any]:
    """Summarize retained authority; never turn an omitted history category into zero."""
    records = {**output_record_payloads_view(projection), **file_state_records_view(projection)}
    candidate = records.get(candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        return {
            "availability": "unavailable",
            "candidate_record_id": candidate_record_id,
            "unavailable_reason": "implementation_candidate_unavailable",
        }
    decisions = [record for record in records.values() if isinstance(record, DecisionAnswerRecord)]
    by_patch = {record.value.consequence_patch_id: record for record in decisions}
    bindings = input_bindings_view(projection)
    pending_records = [candidate_record_id]
    pending_nodes: list[str] = []
    record_ids: set[str] = set()
    node_ids: set[str] = set()
    task_regions: set[str] = set()
    complete = True
    while pending_records or pending_nodes:
        if (
            len(record_ids) >= MAX_PROTOCOL_LINEAGE_RECORDS
            or len(node_ids) >= MAX_PROTOCOL_LINEAGE_NODES
        ):
            complete = False
            break
        if pending_records:
            record_id = pending_records.pop()
            if record_id in record_ids:
                continue
            record = records.get(record_id)
            if record is None:
                complete = False
                continue
            record_ids.add(record_id)
            producer = record.producer_node_id
            if isinstance(producer, str):
                pending_nodes.append(producer)
            if isinstance(record, DecisionAnswerRecord):
                pending_records.extend(record.value.bound_input_record_ids)
            if isinstance(record, SemanticArtifactRecord):
                pending_records.extend(record.value.source_record_ids)
                if record.value.supersedes_record_id is not None:
                    pending_records.append(record.value.supersedes_record_id)
            if isinstance(record, CandidateRecord):
                pending_records.extend(record.value.file_state_record_ids)
                for file_state_id in (
                    record.file_state_record_id,
                    record.value.file_state_record_id,
                ):
                    if file_state_id is not None:
                        pending_records.append(file_state_id)
                superseded_regions = set(record.supersedes_task_region_ids)
                if record.supersedes_task_region_id is not None:
                    superseded_regions.add(record.supersedes_task_region_id)
                pending_records.extend(
                    previous.record_id
                    for previous in records.values()
                    if isinstance(previous, CandidateRecord)
                    and previous.task_region_id in superseded_regions
                )
            for field in ("evaluated_record_ids", "candidate_record_ids", "file_state_record_ids"):
                pending_records.extend(getattr(record, field, ()) or ())
        else:
            node_id = pending_nodes.pop()
            if node_id in node_ids:
                continue
            node = node_payload_view(projection, node_id)
            if node is None:
                complete = False
                continue
            node_ids.add(node_id)
            region = node.get("task_region_id")
            if isinstance(region, str):
                task_regions.add(region)
            for port in sorted(bindings.get(node_id, {})):
                pending_records.extend(bindings[node_id][port].record_ids)
            patch = node.get("patch_id")
            if isinstance(patch, str) and patch in by_patch:
                pending_records.append(by_patch[patch].record_id)
    anchors = {candidate_record_id} | {
        record_id
        for record_id in record_ids
        if isinstance(records.get(record_id), SemanticArtifactRecord)
    }
    relevant_decisions = [
        record
        for record in decisions
        if record.record_id in record_ids
        or anchors.intersection(record.value.bound_input_record_ids)
    ]
    relevant_decisions.sort(key=lambda record: record.record_id)
    accepted = [
        {
            "record_id": record.record_id,
            "producer_node_id": record.producer_node_id,
            "position": record.graph_position,
            "family": record.value.family,
            "disposition": record.value.answer.get("disposition"),
        }
        for record in relevant_decisions
        if record.value.family in {"batch_decision", "correction_decision"}
    ]
    accepted.sort(key=lambda row: (row["position"] or -1, row["record_id"]))
    superseding_plans = [
        record
        for record in records.values()
        if isinstance(record, SemanticArtifactRecord)
        and record.value.semantic_role == "implementation_plan"
        and record.value.supersedes_record_id is not None
        and (record.record_id in record_ids or record.value.supersedes_record_id in anchors)
    ]
    derived_rework = [
        record
        for record in records.values()
        if isinstance(record, GapClassificationRecord)
        and record.value.source == "controller_verified_amendment_rework"
        and record.value.classification == "corrective_work_required"
        and (record.record_id in record_ids or record.producer_node_id in node_ids)
    ]
    corrective_candidates = [
        record
        for record in records.values()
        if isinstance(record, CandidateRecord)
        and record.record_id in record_ids
        and (record.supersedes_task_region_id is not None or record.supersedes_task_region_ids)
    ]
    amendment_producers, unattributed_superseding = _classify_amendment_nodes(
        accepted, superseding_plans
    )
    explicit_corrections = sum(
        row["family"] == "correction_decision" and row["disposition"] == "in_scope_correction"
        for row in accepted
    )
    correction_count = explicit_corrections + len(derived_rework)
    if correction_count == 0 and corrective_candidates:
        correction_count = len(corrective_candidates)
    rejected = [
        {
            "execution_id": attempt.execution_id,
            "node_id": attempt.node_id,
            "answer_attempt_id": rejection.answer_attempt_id,
            "position": rejection.position,
            "category": rejection.failure_diagnostic.category,
        }
        for attempt in execution_attempts_view(projection).values()
        if attempt.node_id in node_ids
        for rejection in attempt.decision_answer_rejections
    ]
    rejected.sort(key=lambda row: (row["position"], row["answer_attempt_id"]))
    governance = governance_history_view(projection)
    human_inputs: list[dict[str, Any]] = []
    governance_sources: list[dict[str, Any]] = []
    for category in (
        "clarifications_by_id",
        "approval_decisions_by_id",
        "authority_decisions_by_id",
        "oversight_decisions_by_id",
    ):
        values = getattr(governance, category)
        for source_id, value in values.object_items():
            node_id = value.node_id
            region = getattr(value, "task_region_id", None)
            target_candidate = getattr(value, "candidate_id", None)
            if (
                node_id not in node_ids
                and region not in task_regions
                and target_candidate != candidate_record_id
            ):
                continue
            raw = value.model_dump(mode="json")
            governance_sources.append(
                {"category": category, "source_id": source_id, "source_sha256": _digest(raw)}
            )
            human_inputs.append(
                {
                    "category": category,
                    "source_id": source_id,
                    "node_id": node_id,
                    "responded": bool(getattr(value, "responded_at", None)),
                    "decision": getattr(value, "decision", None),
                }
            )
    human_inputs.sort(key=lambda row: (row["category"], row["source_id"]))
    governance_sources.sort(key=lambda row: (row["category"], row["source_id"]))
    history = lifecycle_intervention_history_view(projection)
    lifecycle: dict[str, Any] = (
        {"availability": "available", **history.model_dump(mode="json")}
        if history is not None
        else {
            "availability": "unavailable",
            "unavailable_reason": "lifecycle_history_not_retained_by_source_projection",
        }
    )
    positioned_ids = (
        record_ids
        | {record.record_id for record in relevant_decisions}
        | {record.record_id for record in superseding_plans}
        | {record.record_id for record in derived_rework}
    )
    positions = [
        getattr(record, "graph_position", None) or getattr(record, "position", None)
        for record_id, record in records.items()
        if record_id in positioned_ids
    ]
    source_facts = {
        "lineage_record_ids": sorted(record_ids),
        "lineage_node_ids": sorted(node_ids),
        "decisions": [record.model_dump(mode="json") for record in relevant_decisions],
        "superseding_plans": [
            record.model_dump(mode="json")
            for record in sorted(superseding_plans, key=lambda record: record.record_id)
        ],
        "derived_rework": [
            record.model_dump(mode="json")
            for record in sorted(derived_rework, key=lambda record: record.record_id)
        ],
        "corrective_candidates": sorted(record.record_id for record in corrective_candidates),
        "rejections": rejected,
        "governance": governance_sources,
        "lifecycle": lifecycle,
    }
    return {
        "availability": "available"
        if complete and history is not None and not unattributed_superseding
        else "partial",
        "candidate_record_id": candidate_record_id,
        "candidate_publication_position": candidate.graph_position,
        "canonical_record_position_ceiling": max(
            (position for position in positions if isinstance(position, int)), default=None
        ),
        "canonical_record_position_scope": "candidate and plan lineage records, not the global event head",
        "observer_scope": "Same candidate/plan input lineage in the immutable decision-context projection and enclosing sealed request prefix. Counts describe history observed so far, not future absence.",
        "lineage_complete": complete,
        "lineage_record_count": len(record_ids),
        "lineage_node_count": len(node_ids),
        "accepted_correction_count": correction_count if complete else None,
        "accepted_correction_decision_count": sum(
            row["family"] == "correction_decision" for row in accepted
        )
        if complete
        else None,
        "preacceptance_replacement_count": sum(
            row["disposition"] == "replace_plan" for row in accepted
        )
        if complete
        else None,
        "accepted_amendment_count": len(amendment_producers)
        if complete and not unattributed_superseding
        else None,
        "accepted_amendment_count_unit": "distinct exact revise_plan/plan_revision decision producers; replace_plan is preacceptance replacement and unattributed superseding plans remain unknown",
        "unattributed_superseding_plan_count": len(unattributed_superseding),
        "unattributed_superseding_plan_record_ids": list(
            unattributed_superseding[:MAX_PROTOCOL_HISTORY_ITEMS]
        ),
        "derived_corrective_rework_count": len(derived_rework),
        "derived_corrective_rework_record_ids": sorted(
            record.record_id for record in derived_rework
        )[:MAX_PROTOCOL_HISTORY_ITEMS],
        "derived_corrective_rework_record_ids_omitted": max(
            0, len(derived_rework) - MAX_PROTOCOL_HISTORY_ITEMS
        ),
        "corrective_candidate_count": len(corrective_candidates),
        "corrective_candidate_record_ids": sorted(
            record.record_id for record in corrective_candidates
        )[:MAX_PROTOCOL_HISTORY_ITEMS],
        "corrective_candidate_record_ids_omitted": max(
            0, len(corrective_candidates) - MAX_PROTOCOL_HISTORY_ITEMS
        ),
        "superseding_plan_count": len(superseding_plans),
        "superseding_plan_record_ids": sorted(record.record_id for record in superseding_plans)[
            :MAX_PROTOCOL_HISTORY_ITEMS
        ],
        "superseding_plan_record_ids_omitted": max(
            0, len(superseding_plans) - MAX_PROTOCOL_HISTORY_ITEMS
        ),
        "accepted_proceed_count": sum(
            row["family"] == "batch_decision" and row["disposition"] == "proceed"
            for row in accepted
        ),
        "accepted_decisions": accepted[:MAX_PROTOCOL_HISTORY_ITEMS],
        "accepted_decisions_omitted": max(0, len(accepted) - MAX_PROTOCOL_HISTORY_ITEMS),
        "rejected_answer_count": len(rejected) if complete else None,
        "rejected_answers": rejected[:MAX_PROTOCOL_HISTORY_ITEMS],
        "rejected_answers_omitted": max(0, len(rejected) - MAX_PROTOCOL_HISTORY_ITEMS),
        "recorded_governance_input_count": sum(
            row["category"] != "clarifications_by_id" or row["responded"] for row in human_inputs
        )
        if complete
        else None,
        "recorded_governance_observation_count": len(human_inputs),
        "recorded_governance_inputs": human_inputs[:MAX_PROTOCOL_HISTORY_ITEMS],
        "recorded_governance_inputs_omitted": max(
            0, len(human_inputs) - MAX_PROTOCOL_HISTORY_ITEMS
        ),
        "lifecycle": lifecycle,
        "source_facts_sha256": _digest(source_facts),
        "limits": "Ordinary create/start authorization is not intervention. Governance categories retain recorded clarification/approval/authority/oversight inputs only. Lifecycle counts are run-wide. No claim about out-of-band unrecorded human actions or later events is made. Missing/partial history cannot establish zero intervention.",
    }
