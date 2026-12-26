"""Transaction-scoped writers for maintained graph read models."""

from __future__ import annotations

import json

from collections.abc import Mapping
from dataclasses import replace
from itertools import batched
from typing import TYPE_CHECKING, Any, Protocol, cast

from pydantic import ValidationError
from sqlalchemy import LargeBinary, case, cast as sql_cast, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from orchestrator.db import (
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    GraphArtifactReferenceModel,
    GraphEventSummaryModel,
    GraphFinalBlockerViewEntryModel,
    GraphNodeDetailCollectionFactModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
    GraphRegionViewEntryModel,
    GraphTopologyViewEntryModel,
    RunModel,
)
from orchestrator.graph import (
    EventEnvelope,
    EVENT_PAYLOAD_SPECS,
    GraphProjection,
    NodeUsageRecordedPayload,
    ProjectionCheckpointCodecError,
    ProjectionCheckpointIntegrityError,
    StoredArtifactRef,
    checkpoint_schema_is_current,
    initial_projection,
    iter_archival_final_invariant_blockers,
    iter_archival_graph_topology_entries,
    merge_bound_record_ids,
    reduce_event,
    region_snapshot_representation,
    task_region_snapshot_authority_view,
    task_states_view,
    candidate_producing_work_positions_view,
)
from orchestrator.state import ModelTokenUsage
from orchestrator.graph_runtime.store import (
    GRAPH_ARCHIVAL_ENTRY_BYTES,
    GRAPH_READ_CONTRACT_REVISION,
    ARCHIVAL_READ_CONTRACT_KEY,
    READ_CONTRACT_KEY,
    GraphNodeDetailSummary,
    GraphReadModelUnavailable,
    bound_node_detail_owner,
    graph_aggregate_id,
    bound_archival_payload,
    bounded_json_is_partial,
    canonical_json_bytes,
    json_utf8_byte_length,
    pack_node_detail_row,
    projection_from_checkpoint_row,
    retained_cursor,
    summarize_graph_event,
)

if TYPE_CHECKING:
    from orchestrator.graph_runtime.node_detail_readers import NodeDetailCollectionPrefix


class MaintainedReadModelWriter(Protocol):
    """The narrow writer port used by the graph event transaction."""

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None: ...

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None: ...

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None: ...

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None: ...

    async def persist_projection_snapshot(
        self,
        run_id: str,
        projection: GraphProjection,
        position: int,
        *,
        previous_position: int | None = None,
        archival_views_unchanged: bool = False,
    ) -> GraphProjectionSnapshotModel: ...

    async def append_run_usage_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        run_model: RunModel | None = None,
    ) -> None: ...

    async def reset_run_usage_read_model(self, run_id: str) -> None: ...

    async def rebuild_archival_views(
        self,
        run_id: str,
        *,
        batch_size: int,
    ) -> bool: ...


def _artifact_references_from_events(
    events: list[EventEnvelope],
) -> list[tuple[int, StoredArtifactRef]]:
    """Extract validated CAS references from their typed durable owners."""
    references: list[tuple[int, StoredArtifactRef]] = []
    for event in events:
        if event.event_type in {"command_rejected", "graph_patch_rejected"}:
            raw_evidence = event.payload.get("rejection_evidence")
            raw_ref = (
                cast(dict[str, Any], raw_evidence).get("artifact_ref")
                if isinstance(raw_evidence, dict)
                else None
            )
            if isinstance(raw_ref, dict):
                try:
                    ref = StoredArtifactRef.model_validate(raw_ref)
                except ValidationError:
                    continue
                if ref.artifact_id == ref.content_hash:
                    references.append((event.position, ref))
            continue
        if event.event_type == "runner_submission_staged":
            for field in ("payload_ref", "decision_answer_receipt_ref"):
                raw_ref = event.payload.get(field)
                if isinstance(raw_ref, dict):
                    try:
                        ref = StoredArtifactRef.model_validate(raw_ref)
                    except ValidationError:
                        continue
                    if ref.artifact_id == ref.content_hash:
                        references.append((event.position, ref))
            continue
        if event.event_type == "decision_answer_rejected":
            raw_ref = event.payload.get("decision_answer_receipt_ref")
            if isinstance(raw_ref, dict):
                try:
                    ref = StoredArtifactRef.model_validate(raw_ref)
                except ValidationError:
                    continue
                if ref.artifact_id == ref.content_hash:
                    references.append((event.position, ref))
            continue
        if event.event_type != "output_record_accepted":
            continue
        payload = event.payload
        if payload.get("record_type") != "check_result":
            continue
        raw_value = payload.get("value")
        if not isinstance(raw_value, dict):
            continue
        value = cast(dict[str, Any], raw_value)
        for field in ("stdout_ref", "stderr_ref"):
            raw_ref: Any = value.get(field)
            if not isinstance(raw_ref, dict):
                continue
            try:
                ref = StoredArtifactRef.model_validate(raw_ref)
            except ValidationError:
                # The accepted-record schema should prevent this. Keeping the
                # projection narrow avoids authorizing malformed old JSON.
                continue
            if ref.artifact_id == ref.content_hash:
                references.append((event.position, ref))
    return references


def node_detail_summary_from_row(
    row: GraphNodeDetailSummaryModel,
) -> GraphNodeDetailSummary:
    """Decode a maintained node-detail row without transferring ownership to the store."""
    stored_prompt = dict(row.prompt_summary) if row.prompt_summary is not None else None
    read_contract = None
    if stored_prompt is not None:
        raw_contract = stored_prompt.pop(READ_CONTRACT_KEY, None)
        if isinstance(raw_contract, dict):
            read_contract = dict(cast(dict[str, Any], raw_contract))
        if not stored_prompt:
            stored_prompt = None
    return GraphNodeDetailSummary(
        run_id=row.run_id,
        node_id=row.node_id,
        position=row.position,
        kind=row.kind,
        role=row.role,
        state=row.state,
        task_region_id=row.task_region_id,
        semantic_contract=dict(row.semantic_contract),
        readiness_reason=row.readiness_reason,
        usage_summary=dict(row.usage_summary),
        snapshot_authority=(
            dict(row.snapshot_authority) if row.snapshot_authority is not None else None
        ),
        input_ports=cast(dict[str, list[str]], dict(row.input_ports)),
        output_records=[dict(record) for record in row.output_records],
        file_state_records=[dict(record) for record in row.file_state_records],
        leases=[dict(lease) for lease in row.leases],
        active_lease=dict(row.active_lease) if row.active_lease is not None else None,
        callback_history=[dict(event) for event in row.callback_history],
        events=[dict(event) for event in row.events],
        prompt_summary=stored_prompt,
        read_contract=read_contract,
    )


def assign_node_detail_summary_unpacked(
    row: GraphNodeDetailSummaryModel,
    summary: GraphNodeDetailSummary,
) -> None:
    """Assign one summary before an immediate authoritative-fact refresh."""
    row.position = summary.position
    row.kind = summary.kind
    row.role = summary.role
    row.state = summary.state
    row.task_region_id = summary.task_region_id
    row.semantic_contract = dict(summary.semantic_contract)
    row.readiness_reason = summary.readiness_reason
    row.usage_summary = dict(summary.usage_summary)
    row.snapshot_authority = (
        dict(summary.snapshot_authority) if summary.snapshot_authority is not None else None
    )
    row.input_ports = {key: list(value) for key, value in summary.input_ports.items()}
    row.output_records = [dict(record) for record in summary.output_records]
    row.file_state_records = [dict(record) for record in summary.file_state_records]
    row.leases = [dict(lease) for lease in summary.leases]
    row.active_lease = dict(summary.active_lease) if summary.active_lease is not None else None
    row.callback_history = [dict(event) for event in summary.callback_history]
    row.events = [dict(event) for event in summary.events]
    prompt_storage = dict(summary.prompt_summary or {})
    if isinstance(summary.read_contract, dict):
        prompt_storage[READ_CONTRACT_KEY] = dict(summary.read_contract)
    row.prompt_summary = prompt_storage


def assign_node_detail_summary(
    row: GraphNodeDetailSummaryModel,
    summary: GraphNodeDetailSummary,
) -> None:
    """Bound and pack one maintained node-detail row."""
    row.position = summary.position
    row.kind = summary.kind
    row.role = summary.role
    row.state = summary.state
    row.task_region_id = summary.task_region_id
    row.semantic_contract = dict(summary.semantic_contract)
    row.readiness_reason = summary.readiness_reason
    row.usage_summary = dict(summary.usage_summary)
    row.snapshot_authority = (
        dict(summary.snapshot_authority) if summary.snapshot_authority is not None else None
    )
    bounded, metadata = bound_node_detail_owner(
        {
            "input_ports": {key: list(value) for key, value in summary.input_ports.items()},
            "output_records": [dict(record) for record in summary.output_records],
            "file_state_records": [dict(record) for record in summary.file_state_records],
            "leases": [dict(lease) for lease in summary.leases],
            "active_lease": (
                dict(summary.active_lease) if summary.active_lease is not None else None
            ),
            "callback_history": [dict(event) for event in summary.callback_history],
            "events": [dict(event) for event in summary.events],
            "prompt_summary": dict(summary.prompt_summary or {}),
        }
    )
    if isinstance(summary.read_contract, dict):
        old_collections = summary.read_contract.get("collections")
        if isinstance(old_collections, dict):
            for name in (
                "output_records",
                "file_state_records",
                "leases",
                "callback_history",
                "events",
            ):
                old_metadata = cast(dict[str, Any], old_collections).get(name)
                if isinstance(old_metadata, dict):
                    metadata[name] = dict(cast(dict[str, Any], old_metadata))
    row.input_ports = cast(dict[str, list[str]], bounded["input_ports"])
    row.output_records = cast(list[dict[str, Any]], bounded["output_records"])
    row.file_state_records = cast(list[dict[str, Any]], bounded["file_state_records"])
    row.leases = cast(list[dict[str, Any]], bounded["leases"])
    row.active_lease = cast(dict[str, Any] | None, bounded["active_lease"])
    row.callback_history = cast(list[dict[str, Any]], bounded["callback_history"])
    row.events = cast(list[dict[str, Any]], bounded["events"])
    prompt_storage = cast(dict[str, Any], bounded["prompt_summary"] or {})
    prompt_storage[READ_CONTRACT_KEY] = {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "collections": metadata,
    }
    row.prompt_summary = prompt_storage
    pack_node_detail_row(row)


def lease_update_ids(events: list[EventEnvelope]) -> set[str]:
    """Return lease identities whose normalized facts must be refreshed."""
    return {
        lease_id
        for event in events
        if event.event_type
        in {"lease_suspended", "lease_revoked", "lease_expired", "lease_released"}
        and isinstance((lease_id := event.payload.get("lease_id")), str)
    }


def apply_node_detail_events(
    run_id: str,
    events: list[EventEnvelope],
    *,
    position: int,
    existing_node_ids: set[str],
    summaries: dict[str, GraphNodeDetailSummary],
    edge_ports: dict[str, str],
) -> dict[str, GraphNodeDetailSummary]:
    updated: dict[str, GraphNodeDetailSummary] = {}
    known_node_ids = set(existing_node_ids)
    edge_ports = dict(edge_ports)

    for event in events:
        light_event = _node_detail_light_event(event)
        payload = light_event.payload
        if light_event.event_type == "edge_created":
            edge_id = payload.get("edge_id")
            to_port = payload.get("to_port")
            if isinstance(edge_id, str) and isinstance(to_port, str):
                edge_ports[edge_id] = to_port

        direct_node_id = payload.get("node_id")
        if light_event.event_type == "node_created" and isinstance(direct_node_id, str):
            known_node_ids.add(direct_node_id)

        referenced_node_ids = _referenced_node_ids(payload, known_node_ids)
        event_response = _node_event_response(light_event)
        for node_id in sorted(referenced_node_ids):
            summary = summaries.get(node_id)
            if summary is None:
                summary = _empty_node_detail_summary(run_id, node_id, position)
            summary = _append_node_event(
                summary,
                event_response,
                position=position,
                is_callback=_is_callback_history_event(light_event),
            )
            summaries[node_id] = summary
            updated[node_id] = summary

        event_updates = _node_detail_field_updates(light_event, edge_ports, summaries, position)
        for node_id, summary in event_updates.items():
            known_node_ids.add(node_id)
            summaries[node_id] = summary
            updated[node_id] = summary

    return dict(updated)


def _is_verification_report_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "verification_report"
        or payload.get("record_kind") == "verification"
        or payload.get("port") == "verification_report"
        or payload.get("schema") == "VerificationReport"
    )


def _node_detail_field_updates(
    event: EventEnvelope,
    edge_ports: dict[str, str],
    summaries: dict[str, GraphNodeDetailSummary],
    position: int,
) -> dict[str, GraphNodeDetailSummary]:
    payload = event.payload
    updates: dict[str, GraphNodeDetailSummary] = {}
    if event.event_type == "node_created":
        node_id = payload.get("node_id")
        if not isinstance(node_id, str):
            return updates
        summary = summaries.get(node_id) or _empty_node_detail_summary(
            event.run_id,
            node_id,
            position,
        )
        kind = payload.get("kind")
        role = payload.get("role")
        state = payload.get("state")
        updates[node_id] = _replace_summary(
            summary,
            position=position,
            kind=kind if isinstance(kind, str) else summary.kind,
            role=role if isinstance(role, str) else summary.role,
            state=state if isinstance(state, str) else summary.state,
            task_region_id=(
                payload.get("task_region_id")
                if isinstance(payload.get("task_region_id"), str)
                else summary.task_region_id
            ),
            semantic_contract=_node_semantic_contract(payload),
            prompt_summary={
                **(summary.prompt_summary or {}),
                "task_progress": {
                    "step_id": payload.get("step_id"),
                    "task_id": payload.get("task_id"),
                    "title": payload.get("title"),
                    "attempt_number": payload.get("attempt_number"),
                    "ready_position": event.position if state == "ready" else None,
                    "max_attempts": payload.get("max_attempts"),
                    "reason": payload.get("blocker_reason") or payload.get("reason"),
                    "failure_trigger": payload.get("trigger"),
                    "work_started_position": (
                        event.position
                        if state in {"running", "completed", "failed", "blocked", "deferred"}
                        else None
                    ),
                },
            },
            readiness_reason=(state if isinstance(state, str) else summary.readiness_reason),
        )
    elif event.event_type == "node_state_changed":
        node_id = payload.get("node_id")
        new_state = payload.get("new_state")
        if isinstance(node_id, str) and isinstance(new_state, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id,
                node_id,
                position,
            )
            prompt_summary = payload.get("prompt_summary")
            update_fields: dict[str, Any] = {
                "position": position,
                "state": new_state,
                "readiness_reason": new_state,
            }
            retained_prompt = dict(summary.prompt_summary or {})
            if isinstance(prompt_summary, dict):
                retained_prompt.update(cast(dict[str, Any], prompt_summary))
            progress = dict(retained_prompt.get("task_progress", {}))
            if payload.get("attempt_number") is not None:
                progress["attempt_number"] = payload["attempt_number"]
            if new_state == "ready":
                progress["ready_position"] = event.position
            progress["reason"] = payload.get("reason")
            progress["failure_trigger"] = payload.get("trigger")
            if new_state == "running" or (
                progress.get("work_started_position") is None
                and new_state in {"completed", "failed", "blocked", "deferred"}
            ):
                progress["work_started_position"] = event.position
            retained_prompt["task_progress"] = progress
            update_fields["prompt_summary"] = retained_prompt
            updates[node_id] = _replace_summary(summary, **update_fields)
    elif event.event_type == "node_deferred":
        node_id = payload.get("node_id")
        reason = payload.get("reason")
        if isinstance(node_id, str) and isinstance(reason, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id, node_id, position
            )
            updates[node_id] = _replace_summary(summary, position=position, readiness_reason=reason)
    elif event.event_type == "node_usage_recorded":
        node_id = payload.get("node_id")
        if isinstance(node_id, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id, node_id, position
            )
            usage = dict(summary.usage_summary)
            usage["tokens"] = (
                int(usage.get("tokens", 0))
                + int(payload.get("gen_ai_usage_input_tokens", 0))
                + int(payload.get("gen_ai_usage_output_tokens", 0))
            )
            if payload.get("usage_index", 0) == 0:
                usage["actions"] = int(usage.get("actions", 0)) + int(payload.get("num_actions", 0))
                usage["duration_ms"] = int(usage.get("duration_ms", 0)) + int(
                    payload.get("latency_ms", 0)
                )
            updates[node_id] = _replace_summary(summary, position=position, usage_summary=usage)
    elif event.event_type == "node_retired":
        node_id = payload.get("node_id")
        if isinstance(node_id, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id,
                node_id,
                position,
            )
            updates[node_id] = _replace_summary(summary, position=position, state="retired")
    elif event.event_type == "input_bound":
        node_id = payload.get("to_node_id")
        if not isinstance(node_id, str):
            return updates
        port = payload.get("to_port")
        if not isinstance(port, str):
            edge_id = payload.get("edge_id")
            if isinstance(edge_id, str):
                port = edge_ports.get(edge_id)
        if not isinstance(port, str):
            legacy_input = payload.get("input")
            if isinstance(legacy_input, str):
                port = legacy_input
        if not isinstance(port, str):
            return updates
        record_ids = payload.get("record_ids")
        if not isinstance(record_ids, list):
            bound_ids: list[str] = []
        else:
            bound_ids = [
                record_id for record_id in cast(list[Any], record_ids) if isinstance(record_id, str)
            ]
        summary = summaries.get(node_id) or _empty_node_detail_summary(
            event.run_id,
            node_id,
            position,
        )
        input_ports = {key: list(value) for key, value in summary.input_ports.items()}
        input_ports[port] = merge_bound_record_ids(
            str(payload.get("binding_policy", "bind_first")),
            input_ports.get(port, []),
            bound_ids,
            supersedes_record_id=payload.get("supersedes_record_id"),
        )
        updates[node_id] = _replace_summary(summary, position=position, input_ports=input_ports)
    elif event.event_type == "lease_granted":
        node_id = payload.get("node_id")
        if isinstance(node_id, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id,
                node_id,
                position,
            )
            retained_prompt = dict(summary.prompt_summary or {})
            progress = dict(retained_prompt.get("task_progress", {}))
            # Durable execution admission orders work incarnations independently
            # of phase-local attempt numbers and late failure/usage callbacks.
            progress["work_started_position"] = event.position
            retained_prompt["task_progress"] = progress
            updates[node_id] = _replace_summary(
                summary,
                position=position,
                prompt_summary=retained_prompt,
                **_lease_granted_updates(
                    summary,
                    lease_from_grant_payload(
                        payload,
                        summary.kind,
                        summary.task_region_id,
                    ),
                ),
            )
    elif event.event_type in {
        "lease_suspended",
        "lease_revoked",
        "lease_expired",
        "lease_released",
    }:
        lease_id = payload.get("lease_id")
        if not isinstance(lease_id, str):
            return updates
        node_id = payload.get("node_id")
        target_ids = [node_id] if isinstance(node_id, str) else list(summaries)
        for target_id in target_ids:
            summary = summaries.get(target_id)
            if summary is None:
                continue
            active_lease = summary.active_lease
            if not summary.leases and (
                not isinstance(active_lease, dict) or active_lease.get("lease_id") != lease_id
            ):
                continue
            leases: list[dict[str, Any]] = []
            matched = False
            for existing_lease in summary.leases:
                lease = dict(existing_lease)
                if lease.get("lease_id") == lease_id:
                    lease["state"] = event.event_type.removeprefix("lease_")
                    matched = True
                leases.append(lease)
            if not matched and isinstance(active_lease, dict):
                if active_lease.get("lease_id") != lease_id:
                    continue
                lease = dict(active_lease)
                lease["state"] = event.event_type.removeprefix("lease_")
                leases.append(lease)
            updates[target_id] = _replace_summary(
                summary,
                position=position,
                leases=leases,
                active_lease=_selected_lease(leases),
            )
    elif event.event_type == "output_record_accepted":
        node_id = payload.get("producer_node_id")
        record_kind = payload.get("record_kind")
        if (
            isinstance(node_id, str)
            and isinstance(record_kind, str)
            and record_kind != "file_state"
        ):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id,
                node_id,
                position,
            )
            records = [dict(record) for record in summary.output_records]
            accepted_record = dict(payload)
            progress = (summary.prompt_summary or {}).get("task_progress", {})
            if isinstance(progress, dict):
                attempt_number = cast(dict[str, Any], progress).get("attempt_number")
                if type(attempt_number) is int:
                    accepted_record["producer_attempt_number"] = attempt_number
                work_position = cast(dict[str, Any], progress).get("work_started_position")
                if type(work_position) is int:
                    accepted_record["producer_work_position"] = work_position
            records.append(accepted_record)
            updates[node_id] = _replace_summary(
                summary,
                position=position,
                output_records=records,
            )
    elif event.event_type == "file_state_accepted":
        node_id = payload.get("producer_node_id")
        if isinstance(node_id, str):
            summary = summaries.get(node_id) or _empty_node_detail_summary(
                event.run_id,
                node_id,
                position,
            )
            records = [dict(record) for record in summary.file_state_records]
            record = _compact_file_state_record(payload)
            records.append(record)
            updates[node_id] = _replace_summary(
                summary,
                position=position,
                file_state_records=records,
            )
    return updates


def _replace_summary(
    summary: GraphNodeDetailSummary,
    **updates: Any,
) -> GraphNodeDetailSummary:
    return replace(summary, **updates)


def _node_semantic_contract(payload: dict[str, Any]) -> dict[str, Any]:
    """Durable scalar owner facts, independent of the retained event tail."""
    keys = (
        "objective",
        "work_mode",
        "scope",
        "bound_requirement_ids",
        "inputs",
        "outputs",
        "acceptance",
        "command_binding",
        "command_definition",
        "hidden_oracle_command",
        "rubric",
        "recovery_reason",
        "semantic_stage",
        "planning_horizon",
        "semantic_schema_id",
        "semantic_schema_version",
        "declared_batch_id",
        "declared_batch_ids",
    )
    return {key: payload[key] for key in keys if key in payload and payload[key] is not None}


def _empty_node_detail_summary(
    run_id: str,
    node_id: str,
    position: int,
) -> GraphNodeDetailSummary:
    return GraphNodeDetailSummary(
        run_id=run_id,
        node_id=node_id,
        position=position,
        kind=None,
        role=None,
        state=None,
        task_region_id=None,
        semantic_contract={},
        readiness_reason=None,
        usage_summary={},
        snapshot_authority=None,
        input_ports={},
        output_records=[],
        file_state_records=[],
        leases=[],
        active_lease=None,
        callback_history=[],
        events=[],
    )


def _append_node_event(
    summary: GraphNodeDetailSummary,
    event_response: dict[str, Any],
    *,
    position: int,
    is_callback: bool,
) -> GraphNodeDetailSummary:
    events = [dict(event) for event in summary.events]
    events.append(dict(event_response))
    callback_history = [dict(event) for event in summary.callback_history]
    if is_callback:
        callback_history.append(dict(event_response))
    return _replace_summary(
        summary,
        position=position,
        events=events,
        callback_history=callback_history,
    )


def _is_callback_history_event(event: EventEnvelope) -> bool:
    if event.event_type in {
        "callback_accepted",
        "callback_rejected_stale",
        "callback_rejected_conflict",
        "callback_duplicate_returned",
        "agent_died",
    }:
        return True
    return (
        event.event_type == "node_state_changed"
        and event.payload.get("trigger") == "runtime_start_acknowledged"
    )


def _node_detail_light_event(event: EventEnvelope) -> EventEnvelope:
    retained_fields = EVENT_PAYLOAD_SPECS[event.event_type].node_detail
    payload = {key: value for key, value in event.payload.items() if key in retained_fields}
    # Lifecycle completion is accepted canonical audit, but its reserved owner
    # is not a graph node and must not invalidate or manufacture node detail.
    if (
        event.event_type == "output_record_accepted"
        and payload.get("producer_node_id") == "run_lifecycle"
        and payload.get("record_kind") == "output"
        and payload.get("port") == "completion_decision"
        and payload.get("schema") == "CompletionDecision"
    ):
        payload.pop("producer_node_id")
    value = event.payload.get("value")
    if _is_verification_report_payload(event.payload) and isinstance(value, dict):
        typed_value = cast(dict[str, Any], value)
        compact_value: dict[str, Any] = {}
        outcome = typed_value.get("outcome")
        if isinstance(outcome, str):
            compact_value["outcome"] = outcome
        reason = typed_value.get("reason")
        if isinstance(reason, str):
            compact_value["reason"] = reason
        grades = typed_value.get("grades")
        if grades is not None:
            compact_value["grades"] = grades
        if compact_value:
            payload["value"] = compact_value
    return event.model_copy(update={"payload": payload})


def _node_event_response(event: EventEnvelope) -> dict[str, Any]:
    summary = summarize_graph_event(event)
    return {
        "event_id": summary.event_id,
        "event_type": summary.event_type,
        "run_id": summary.run_id,
        "position": summary.position,
        "timestamp": summary.timestamp,
        "payload": summary.payload,
    }


def _referenced_node_ids(payload: dict[str, Any], known_node_ids: set[str]) -> set[str]:
    node_ids: set[str] = set()
    _collect_node_references(payload, known_node_ids, node_ids, key=None)
    return node_ids


def _collect_node_references(
    value: Any,
    known_node_ids: set[str],
    node_ids: set[str],
    *,
    key: str | None,
) -> None:
    if isinstance(value, dict):
        for child_key, child_value in cast(dict[str, Any], value).items():
            _collect_node_references(child_value, known_node_ids, node_ids, key=child_key)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            _collect_node_references(item, known_node_ids, node_ids, key=key)
    elif isinstance(value, str):
        if value in known_node_ids or (key is not None and _looks_like_node_key(key)):
            node_ids.add(value)


def _looks_like_node_key(key: str) -> bool:
    return key == "node_id" or key.endswith("_node_id") or key.endswith("_node_ids")


def lease_from_grant_payload(
    payload: dict[str, Any],
    known_kind: str | None,
    known_task_region_id: str | None = None,
) -> dict[str, Any]:
    lease: dict[str, Any] = {
        "lease_id": payload["lease_id"],
        "node_id": payload["node_id"],
        "state": "active",
    }
    generation = payload.get("generation")
    if isinstance(generation, int):
        lease["generation"] = generation
    for key in (
        "session_id",
        "expires_at",
        "execution_id",
        "base_snapshot_id",
        "task_region_id",
        "cache_authority_hash",
    ):
        value = payload.get(key)
        if isinstance(value, str):
            lease[key] = value
    if "task_region_id" not in lease and known_task_region_id is not None:
        lease["task_region_id"] = known_task_region_id
    kind = payload.get("kind")
    if isinstance(kind, str):
        lease["kind"] = kind
    elif known_kind is not None:
        lease["kind"] = known_kind
    resource_claims = payload.get("resource_claims")
    if isinstance(resource_claims, list):
        lease["resource_claims"] = resource_claims
    return lease


def _lease_granted_updates(
    summary: GraphNodeDetailSummary,
    lease: dict[str, Any],
) -> dict[str, Any]:
    leases = [dict(existing_lease) for existing_lease in summary.leases]
    leases.append(dict(lease))
    return {"leases": leases, "active_lease": _selected_lease(leases)}


def _selected_lease(leases: list[dict[str, Any]]) -> dict[str, Any] | None:
    for lease in leases:
        if lease.get("state") == "active":
            return dict(lease)
    return None


def _input_bound_edge_ids_needing_ports(events: list[EventEnvelope]) -> set[str]:
    edge_ids: set[str] = set()
    for event in events:
        if event.event_type != "input_bound":
            continue
        if isinstance(event.payload.get("to_port"), str):
            continue
        edge_id = event.payload.get("edge_id")
        if isinstance(edge_id, str):
            edge_ids.add(edge_id)
    return edge_ids


def _classification_summary(record: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "verdict": record.get("verdict"),
        "total_paths": 0,
        "needs_gatekeeper": 0,
        "classifications": {},
    }
    class_counts: dict[str, int] = {}
    entries = record.get("paths", record.get("classifications"))
    if isinstance(entries, list):
        for raw_entry in cast(list[Any], entries):
            if not isinstance(raw_entry, dict):
                continue
            entry = cast(dict[str, Any], raw_entry)
            summary["total_paths"] = int(summary["total_paths"]) + 1
            if entry.get("needs_gatekeeper") is True:
                summary["needs_gatekeeper"] = int(summary["needs_gatekeeper"]) + 1
            classification = entry.get("classification")
            if isinstance(classification, str):
                class_counts[classification] = class_counts.get(classification, 0) + 1
    summary["classifications"] = class_counts
    return summary


def _compact_file_state_record(payload: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "classification_summary": _classification_summary(payload),
    }
    for key in (
        "record_id",
        "record_kind",
        "port",
        "producer_node_id",
        "schema",
        "snapshot_id",
        "verdict",
        "patch_bundle_id",
    ):
        value = payload.get(key)
        if isinstance(value, str):
            record[key] = value
    diff_summary = payload.get("diff_summary")
    if isinstance(diff_summary, dict):
        record["diff_summary"] = dict(cast(dict[str, Any], diff_summary))
    return record


class GraphMaintainedReadModelWriter:
    """Stage maintained graph read models in a caller's transaction.

    This writer deliberately owns no transaction boundary.  In particular, the
    store still stages event and outbox rows before it invokes this owner, and
    the caller decides whether all of those staged changes are committed or
    rolled back together.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def assign_node_detail_summary(
        self,
        row: GraphNodeDetailSummaryModel,
        summary: GraphNodeDetailSummary,
    ) -> None:
        """Pack a summary through the writer-owned row contract."""
        assign_node_detail_summary(row, summary)

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        """Stage compact summary rows for newly stored graph events."""
        if not events:
            return
        from orchestrator.graph_runtime.store import summarize_graph_event

        self._session.add_all(
            [
                GraphEventSummaryModel(
                    run_id=summary.run_id,
                    position=summary.position,
                    event_id=summary.event_id,
                    event_type=summary.event_type,
                    timestamp=summary.timestamp,
                    payload=summary.payload,
                )
                for summary in (summarize_graph_event(event) for event in events)
            ]
        )
        await self._session.flush()

    async def persist_projection_snapshot(
        self,
        run_id: str,
        projection: GraphProjection,
        position: int,
        *,
        previous_position: int | None = None,
        archival_views_unchanged: bool = False,
    ) -> GraphProjectionSnapshotModel:
        """Stage a supplied complete projection and its bounded serving owner."""
        from orchestrator.graph_runtime.store import (
            assign_projection_checkpoint,
            assign_projection_snapshot,
        )

        row = await self._session.get(GraphProjectionSnapshotModel, run_id)
        if row is None:
            row = GraphProjectionSnapshotModel(run_id=run_id)
            self._session.add(row)
        assign_projection_snapshot(row, run_id, projection, position)
        checkpoint = await self._session.get(GraphProjectionCheckpointModel, run_id)
        if checkpoint is None:
            checkpoint = GraphProjectionCheckpointModel(run_id=run_id)
            self._session.add(checkpoint)
        assign_projection_checkpoint(checkpoint, run_id, projection, position)
        archival = await self._session.get(GraphArchivalViewCheckpointModel, run_id)
        if archival is None:
            self._session.add(
                GraphArchivalViewCheckpointModel(
                    run_id=run_id, position=0, target_position=position
                )
            )
        elif archival.position != position or archival.target_position is not None:
            if (
                archival_views_unchanged
                and previous_position is not None
                and archival.position == previous_position
                and archival.target_position is None
            ):
                archival.position = position
            else:
                archival.target_position = position
        await self._session.flush()
        return row

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        """Stage exact artifact authorization facts for accepted graph output."""
        references = _artifact_references_from_events(events)
        if not references:
            return
        for position, ref in references:
            key = (run_id, ref.content_hash)
            row = await self._session.get(GraphArtifactReferenceModel, key)
            if row is None:
                self._session.add(
                    GraphArtifactReferenceModel(
                        run_id=run_id,
                        content_hash=ref.content_hash,
                        artifact_id=ref.artifact_id,
                        size_bytes=ref.size_bytes,
                        media_type=ref.media_type,
                        encoding=ref.encoding,
                        storage_uri=ref.storage_uri,
                        position=position,
                    )
                )
                continue
            # A content hash has one immutable identity. Retaining the first
            # accepted reference makes duplicate output idempotent while a
            # conflicting claimed identity remains unavailable for serving.
            if (
                row.artifact_id != ref.artifact_id
                or row.size_bytes != ref.size_bytes
                or row.storage_uri != ref.storage_uri
            ):
                raise ValueError(
                    f"conflicting durable artifact reference for {run_id}:{ref.content_hash}"
                )
        await self._session.flush()

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        """Incrementally stage compact node-detail rows and normalized facts."""
        if not events:
            return
        current_position = max(event.position for event in events)
        checkpoint = await self._session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        if checkpoint is not None and checkpoint.position != expected_position:
            await self._delete_node_detail_summaries(run_id)
            return
        if checkpoint is None and expected_position != 0:
            await self._delete_node_detail_summaries(run_id)
            return

        changed_lease_ids = lease_update_ids(events)
        lease_rows = await self._node_detail_rows_for_leases(run_id, changed_lease_ids)
        rows = await self._node_detail_rows_for_events(run_id, events, set(lease_rows))
        rows.update(lease_rows)
        created_node_ids = {
            node_id
            for event in events
            if event.event_type == "node_created"
            and isinstance((node_id := event.payload.get("node_id")), str)
        }
        referenced_node_ids: set[str] = set()
        for event in events:
            referenced_node_ids.update(
                _referenced_node_ids(_node_detail_light_event(event).payload, set())
            )
        if checkpoint is not None and any(
            node_id not in rows and node_id not in created_node_ids
            for node_id in referenced_node_ids
        ):
            await self._delete_node_detail_summaries(run_id)
            return
        summaries = {node_id: node_detail_summary_from_row(row) for node_id, row in rows.items()}
        edge_ports = await self._edge_ports_for_input_bounds(run_id, events)
        updated = apply_node_detail_events(
            run_id,
            events,
            position=current_position,
            existing_node_ids=set(summaries),
            summaries=summaries,
            edge_ports=edge_ports,
        )
        if projection is not None:
            canonical_positions = candidate_producing_work_positions_view(projection)
            for node_id, summary in list(updated.items()):
                records = [dict(record) for record in summary.output_records]
                for record in records:
                    record_id = record.get("record_id")
                    if isinstance(record_id, str) and record_id in canonical_positions:
                        record["producer_work_position"] = canonical_positions[record_id]
                updated[node_id] = _replace_summary(summary, output_records=records)
        from orchestrator.graph_runtime.node_detail_readers import GraphNodeDetailReader

        facts_absent = False
        if checkpoint is None and expected_position == 0:
            from orchestrator.db import GraphNodeDetailCollectionFactModel

            existing_fact = await self._session.scalar(
                select(GraphNodeDetailCollectionFactModel.run_id)
                .where(GraphNodeDetailCollectionFactModel.run_id == run_id)
                .limit(1)
            )
            facts_absent = existing_fact is None
        affected = await self._upsert_node_detail_collection_facts(
            run_id,
            events,
            summaries=updated,
            facts_absent=facts_absent,
        )
        # Read the prefixes first, so that one flush writes each summary row once.
        reader = GraphNodeDetailReader(self._session)
        prefixes: dict[str, dict[str, NodeDetailCollectionPrefix]] = {}
        for group in batched(affected.items(), 100):
            prefixes.update(await reader.read_collection_prefixes(run_id, dict(group)))
        for summary in updated.values():
            row = rows.get(summary.node_id)
            if row is None:
                row = GraphNodeDetailSummaryModel(run_id=run_id, node_id=summary.node_id)
                self._session.add(row)
            if summary.node_id in affected:
                assign_node_detail_summary_unpacked(row, summary)
            else:
                assign_node_detail_summary(row, summary)
            rows[summary.node_id] = row
        for node_id, node_prefixes in prefixes.items():
            row = rows.get(node_id)
            if row is not None:
                self._refresh_node_detail_collections(
                    row, prefixes=node_prefixes, position=current_position
                )
        if projection is not None:
            await self._sync_node_detail_snapshot_authority(run_id, events, projection)
        if checkpoint is None:
            self._session.add(
                GraphNodeDetailSummaryCheckpointModel(
                    run_id=run_id,
                    position=current_position,
                )
            )
        else:
            checkpoint.position = current_position
        await self._session.flush()

    async def _delete_node_detail_summaries(self, run_id: str) -> None:
        from orchestrator.db import GraphNodeDetailCollectionFactModel

        await self._session.execute(
            delete(GraphNodeDetailCollectionFactModel).where(
                GraphNodeDetailCollectionFactModel.run_id == run_id
            )
        )
        await self._session.execute(
            delete(GraphNodeDetailSummaryModel).where(GraphNodeDetailSummaryModel.run_id == run_id)
        )
        await self._session.execute(
            delete(GraphNodeDetailSummaryCheckpointModel).where(
                GraphNodeDetailSummaryCheckpointModel.run_id == run_id
            )
        )
        await self._session.flush()

    async def _sync_node_detail_snapshot_authority(
        self,
        run_id: str,
        events: list[EventEnvelope],
        projection: GraphProjection,
    ) -> None:
        region_ids = {
            task_region_id
            for event in events
            if isinstance((task_region_id := event.payload.get("task_region_id")), str)
        }
        authority_by_region = task_region_snapshot_authority_view(projection)
        for task_region_id in sorted(region_ids):
            await self._session.execute(
                update(GraphNodeDetailSummaryModel)
                .where(GraphNodeDetailSummaryModel.run_id == run_id)
                .where(GraphNodeDetailSummaryModel.task_region_id == task_region_id)
                .values(
                    snapshot_authority=region_snapshot_representation(
                        authority_by_region.get(task_region_id)
                    )
                )
            )

    async def _node_detail_rows_for_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        known_node_ids: set[str],
    ) -> dict[str, GraphNodeDetailSummaryModel]:
        node_ids: set[str] = set()
        for event in events:
            light_event = _node_detail_light_event(event)
            node_ids.update(_referenced_node_ids(light_event.payload, set()))
        node_ids.update(known_node_ids)
        if not node_ids:
            return {}
        result = await self._session.execute(
            select(GraphNodeDetailSummaryModel)
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
            .where(GraphNodeDetailSummaryModel.node_id.in_(sorted(node_ids)))
        )
        return {row.node_id: row for row in result.scalars()}

    async def _node_detail_rows_for_leases(
        self,
        run_id: str,
        lease_ids: set[str],
    ) -> dict[str, GraphNodeDetailSummaryModel]:
        if not lease_ids:
            return {}
        node_result = await self._session.execute(
            select(GraphNodeDetailCollectionFactModel.node_id)
            .where(GraphNodeDetailCollectionFactModel.run_id == run_id)
            .where(GraphNodeDetailCollectionFactModel.collection_name == "leases")
            .where(GraphNodeDetailCollectionFactModel.item_key.in_(sorted(lease_ids)))
        )
        node_ids = sorted({str(node_id) for node_id in node_result.scalars()})
        if not node_ids:
            return {}
        result = await self._session.execute(
            select(GraphNodeDetailSummaryModel)
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
            .where(GraphNodeDetailSummaryModel.node_id.in_(node_ids))
        )
        return {row.node_id: row for row in result.scalars()}

    async def _upsert_node_detail_collection_facts(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        summaries: dict[str, GraphNodeDetailSummary],
        facts_absent: bool = False,
    ) -> dict[str, set[str]]:
        """Apply event-targeted normalized collection facts.

        Facts are keyed by their canonical public ordering identity.  Updating
        an old lease therefore replaces one row, while inserting a record with
        a lexically lower id naturally dirties the retained prefix without
        requiring the discarded summary tail.
        """

        affected: dict[str, set[str]] = {}
        # The last write to a key wins and keeps the key's first place in line.
        pending: dict[tuple[str, str, str], tuple[int, str]] = {}

        def upsert(
            node_id: str,
            collection_name: str,
            item_key: str,
            position: int,
            payload: dict[str, Any],
        ) -> None:
            if len(canonical_json_bytes(payload)) <= GRAPH_ARCHIVAL_ENTRY_BYTES:
                bounded_payload = payload
            else:
                bounded_payload = bound_archival_payload(
                    run_id,
                    f"node_detail.{collection_name}",
                    payload,
                )
            payload_json = canonical_json_bytes(bounded_payload).decode()
            pending[(node_id, collection_name, item_key)] = (position, payload_json)
            affected.setdefault(node_id, set()).add(collection_name)

        async def write_pending() -> None:
            nonlocal facts_absent
            existing = {} if facts_absent else await self._collection_facts(run_id, list(pending))
            for key, (position, payload_json) in pending.items():
                row = existing.get(key)
                if row is None:
                    node_id, collection_name, item_key = key
                    row = GraphNodeDetailCollectionFactModel(
                        run_id=run_id,
                        node_id=node_id,
                        collection_name=collection_name,
                        item_key=item_key,
                    )
                    self._session.add(row)
                row.position = position
                row.payload_json = payload_json
                row.payload_bytes = len(payload_json.encode())
            pending.clear()
            # Rows staged above now exist, so a later write must look for them.
            facts_absent = False

        for event in events:
            light_event = _node_detail_light_event(event)
            payload = light_event.payload
            node_ids = _referenced_node_ids(payload, set())
            event_payload = _node_event_response(light_event)
            event_key = f"{light_event.position:020d}"
            for node_id in sorted(node_ids):
                upsert(node_id, "events", event_key, light_event.position, event_payload)
                if _is_callback_history_event(light_event):
                    upsert(
                        node_id,
                        "callback_history",
                        event_key,
                        light_event.position,
                        event_payload,
                    )

            if light_event.event_type == "output_record_accepted":
                node_id = payload.get("producer_node_id")
                record_id = payload.get("record_id")
                record_kind = payload.get("record_kind")
                if (
                    isinstance(node_id, str)
                    and isinstance(record_id, str)
                    and isinstance(record_kind, str)
                    and record_kind != "file_state"
                ):
                    accepted_record = dict(payload)
                    summary = summaries.get(node_id)
                    if summary is not None:
                        retained_record = next(
                            (
                                record
                                for record in summary.output_records
                                if record.get("record_id") == record_id
                            ),
                            None,
                        )
                        if (
                            retained_record is not None
                            and type(retained_record.get("producer_attempt_number")) is int
                        ):
                            accepted_record["producer_attempt_number"] = retained_record[
                                "producer_attempt_number"
                            ]
                        if (
                            retained_record is not None
                            and type(retained_record.get("producer_work_position")) is int
                        ):
                            accepted_record["producer_work_position"] = retained_record[
                                "producer_work_position"
                            ]
                    upsert(
                        node_id,
                        "output_records",
                        record_id,
                        light_event.position,
                        accepted_record,
                    )
            elif light_event.event_type == "file_state_accepted":
                node_id = payload.get("producer_node_id")
                record_id = payload.get("record_id")
                if isinstance(node_id, str) and isinstance(record_id, str):
                    upsert(
                        node_id,
                        "file_state_records",
                        record_id,
                        light_event.position,
                        _compact_file_state_record(payload),
                    )
            elif light_event.event_type == "lease_granted":
                node_id = payload.get("node_id")
                lease_id = payload.get("lease_id")
                if isinstance(node_id, str) and isinstance(lease_id, str):
                    summary = summaries.get(node_id)
                    upsert(
                        node_id,
                        "leases",
                        lease_id,
                        light_event.position,
                        lease_from_grant_payload(
                            payload,
                            summary.kind if summary is not None else None,
                            summary.task_region_id if summary is not None else None,
                        ),
                    )
            elif light_event.event_type in {
                "lease_suspended",
                "lease_revoked",
                "lease_expired",
                "lease_released",
            }:
                lease_id = payload.get("lease_id")
                if not isinstance(lease_id, str):
                    continue
                # The query below must see a lease granted earlier in this batch.
                await write_pending()
                lease_payload_bytes = func.length(
                    sql_cast(GraphNodeDetailCollectionFactModel.payload_json, LargeBinary)
                )
                fact_result = await self._session.execute(
                    select(
                        GraphNodeDetailCollectionFactModel.node_id,
                        GraphNodeDetailCollectionFactModel.position,
                        case(
                            (
                                lease_payload_bytes <= GRAPH_ARCHIVAL_ENTRY_BYTES,
                                GraphNodeDetailCollectionFactModel.payload_json,
                            ),
                            else_=None,
                        ).label("bounded_payload_json"),
                        lease_payload_bytes.label("actual_payload_bytes"),
                    )
                    .where(GraphNodeDetailCollectionFactModel.run_id == run_id)
                    .where(GraphNodeDetailCollectionFactModel.collection_name == "leases")
                    .where(GraphNodeDetailCollectionFactModel.item_key == lease_id)
                )
                for fact in fact_result:
                    if int(fact.actual_payload_bytes or 0) > GRAPH_ARCHIVAL_ENTRY_BYTES:
                        raise GraphReadModelUnavailable(
                            run_id,
                            "node_detail",
                            "collection_fact_exceeds_byte_cap",
                            current_position=light_event.position,
                        )
                    lease = cast(dict[str, Any], json.loads(str(fact.bounded_payload_json)))
                    lease["state"] = light_event.event_type.removeprefix("lease_")
                    if fact.node_id not in node_ids:
                        upsert(
                            fact.node_id,
                            "events",
                            event_key,
                            light_event.position,
                            event_payload,
                        )
                    upsert(
                        fact.node_id,
                        "leases",
                        lease_id,
                        light_event.position,
                        lease,
                    )
        await write_pending()
        return affected

    async def _collection_facts(
        self, run_id: str, keys: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], GraphNodeDetailCollectionFactModel]:
        """Load the stored rows for these (node, collection, item) keys together."""
        if not keys:
            return {}
        wanted = set(keys)
        collection_names = {key[1] for key in keys}
        found: dict[tuple[str, str, str], GraphNodeDetailCollectionFactModel] = {}
        # SQLite bounds the number of variables in one statement.
        for item_keys in batched(sorted({key[2] for key in keys}), 500):
            rows = await self._session.scalars(
                select(GraphNodeDetailCollectionFactModel).where(
                    GraphNodeDetailCollectionFactModel.run_id == run_id,
                    GraphNodeDetailCollectionFactModel.collection_name.in_(collection_names),
                    GraphNodeDetailCollectionFactModel.item_key.in_(item_keys),
                )
            )
            for row in rows:
                key = (row.node_id, row.collection_name, row.item_key)
                if key in wanted:
                    found[key] = row
        return found

    def _refresh_node_detail_collections(
        self,
        row: GraphNodeDetailSummaryModel,
        *,
        prefixes: Mapping[str, NodeDetailCollectionPrefix],
        position: int,
    ) -> None:
        """Refresh affected prefixes with scalar counts and capped fact reads."""
        current_values: dict[str, list[dict[str, Any]]] = {
            "output_records": [dict(item) for item in row.output_records],
            "file_state_records": [dict(item) for item in row.file_state_records],
            "leases": [dict(item) for item in row.leases],
            "callback_history": [dict(item) for item in row.callback_history],
            "events": [dict(item) for item in row.events],
        }
        totals: dict[str, int] = {}
        active_lease = dict(row.active_lease) if row.active_lease is not None else None
        for name, prefix in sorted(prefixes.items()):
            current_values[name] = list(prefix.items)
            totals[name] = prefix.total_known
            if name == "leases":
                active_lease = prefix.selected_lease

        prompt_summary = dict(row.prompt_summary or {})
        old_contract = prompt_summary.pop(READ_CONTRACT_KEY, None)
        bounded, metadata = bound_node_detail_owner(
            {
                "input_ports": dict(row.input_ports),
                **current_values,
                "active_lease": active_lease,
                "prompt_summary": prompt_summary,
            }
        )
        if isinstance(old_contract, dict):
            old_collections = cast(dict[str, Any], old_contract).get("collections")
            if isinstance(old_collections, dict):
                for name, old_metadata in cast(dict[str, Any], old_collections).items():
                    if name not in prefixes and isinstance(old_metadata, dict):
                        metadata[name] = dict(cast(dict[str, Any], old_metadata))

        exact_metadata: dict[str, dict[str, Any]] = {}
        for name, total_known in totals.items():
            retained = cast(list[dict[str, Any]], bounded[name])
            collection_meta = cast(dict[str, Any], metadata[name])
            truncated = (
                bool(collection_meta.get("truncated"))
                or total_known > len(retained)
                or bounded_json_is_partial(retained)
            )
            next_cursor: str | int | None = None
            if truncated:
                if (
                    name in {"events", "callback_history"}
                    and retained
                    and isinstance(retained[-1].get("position"), int)
                ):
                    next_cursor = int(retained[-1]["position"]) + 1
                else:
                    next_cursor = retained_cursor(retained) or len(retained)
            collection_meta.update(
                {
                    "total_known": total_known,
                    "truncated": truncated,
                    "next_cursor": next_cursor,
                    "original_bytes": None,
                    "sha256": None,
                }
            )
            exact_metadata[name] = {
                "total_known": total_known,
                "truncated": truncated,
                "next_cursor": next_cursor,
                "original_bytes": None,
                "sha256": None,
            }

        row.output_records = cast(list[dict[str, Any]], bounded["output_records"])
        row.file_state_records = cast(list[dict[str, Any]], bounded["file_state_records"])
        row.leases = cast(list[dict[str, Any]], bounded["leases"])
        row.active_lease = cast(dict[str, Any] | None, bounded["active_lease"])
        row.callback_history = cast(list[dict[str, Any]], bounded["callback_history"])
        row.events = cast(list[dict[str, Any]], bounded["events"])
        prompt_storage = cast(dict[str, Any], bounded["prompt_summary"] or {})
        prompt_storage[READ_CONTRACT_KEY] = {
            "revision": GRAPH_READ_CONTRACT_REVISION,
            "collections": metadata,
        }
        row.prompt_summary = prompt_storage
        row.position = position
        pack_node_detail_row(row)

        packed_prompt = dict(row.prompt_summary or {})
        packed_contract = packed_prompt.get(READ_CONTRACT_KEY)
        if isinstance(packed_contract, dict):
            packed_collections = cast(dict[str, Any], packed_contract).get("collections")
            if isinstance(packed_collections, dict):
                for name, exact in exact_metadata.items():
                    packed = cast(dict[str, Any], packed_collections).get(name)
                    if isinstance(packed, dict):
                        cast(dict[str, Any], packed).update(exact)
                row.prompt_summary = packed_prompt

    async def _edge_ports_for_input_bounds(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> dict[str, str]:
        edge_ids = _input_bound_edge_ids_needing_ports(events)
        if not edge_ids:
            return {}
        edge_id_expr = func.json_extract(EventV2Model.payload, "$.payload.edge_id")
        result = await self._session.execute(
            select(
                edge_id_expr.label("edge_id"),
                func.json_extract(EventV2Model.payload, "$.payload.to_port").label("to_port"),
            )
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type == "edge_created")
            .where(edge_id_expr.in_(sorted(edge_ids)))
        )
        ports: dict[str, str] = {}
        for row in result.mappings():
            edge_id = row.get("edge_id")
            to_port = row.get("to_port")
            if isinstance(edge_id, str) and isinstance(to_port, str):
                ports[edge_id] = to_port
        return ports

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        """Stage the complete checkpoint and bounded serving snapshot."""
        if not events:
            return
        from orchestrator.graph_runtime.store import (
            archival_views_are_semantically_unchanged,
            assign_projection_checkpoint,
            assign_projection_snapshot,
        )

        # A supplied projection replaces the envelope, so do not decode the old one.
        row = await self._session.get(
            GraphProjectionCheckpointModel,
            run_id,
            options=(
                None if projection is None else [defer(GraphProjectionCheckpointModel.envelope)]
            ),
        )
        if projection is None:
            projection = initial_projection() if row is None and expected_position == 0 else None
            if projection is None:
                invalid_cache = (
                    row is None
                    or row.position != expected_position
                    or not checkpoint_schema_is_current(row.projection_schema_version)
                )
                if not invalid_cache:
                    assert row is not None
                    try:
                        projection = projection_from_checkpoint_row(row)
                    except (
                        ValidationError,
                        ValueError,
                        ProjectionCheckpointCodecError,
                        ProjectionCheckpointIntegrityError,
                    ):
                        invalid_cache = True
                if invalid_cache:
                    await self._session.execute(
                        delete(GraphProjectionCheckpointModel).where(
                            GraphProjectionCheckpointModel.run_id == run_id
                        )
                    )
                    await self._session.flush()
                    return
                assert projection is not None
            previous_projection = projection
            for event in events:
                projection = reduce_event(projection, event, enforce_relationships=True)

        position = expected_position + len(events)
        snapshot_row = await self._session.get(GraphProjectionSnapshotModel, run_id)
        if snapshot_row is None:
            snapshot_row = GraphProjectionSnapshotModel(run_id=run_id)
            self._session.add(snapshot_row)
        assign_projection_snapshot(snapshot_row, run_id, projection, position)
        checkpoint_row = row
        if checkpoint_row is None:
            checkpoint_row = GraphProjectionCheckpointModel(run_id=run_id)
            self._session.add(checkpoint_row)
        assign_projection_checkpoint(checkpoint_row, run_id, projection, position)
        archival = await self._session.get(GraphArchivalViewCheckpointModel, run_id)
        if archival is None:
            self._session.add(
                GraphArchivalViewCheckpointModel(
                    run_id=run_id,
                    position=0,
                    target_position=position,
                )
            )
        elif archival.position != position or archival.target_position is not None:
            if (
                archival.position == expected_position
                and archival.target_position is None
                and previous_projection is not None
                and archival_views_are_semantically_unchanged(previous_projection, projection)
            ):
                archival.position = position
            else:
                archival.target_position = position
        await self._session.flush()

    async def append_run_usage_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        run_model: RunModel | None = None,
    ) -> None:
        """Stage idempotent graph usage facts in the caller's transaction."""
        model = run_model or await self._session.get(RunModel, run_id)
        if model is None:
            return
        existing = list(model.token_usage_by_model or [])
        recorded_keys = {
            entry["graph_usage_key"]
            for entry in existing
            if isinstance(entry.get("graph_usage_key"), str)
        }
        for event in events:
            if event.event_type != "node_usage_recorded":
                continue
            usage = NodeUsageRecordedPayload.model_validate(event.payload)
            if usage.usage_key in recorded_keys:
                continue
            usage_record = ModelTokenUsage(
                model=usage.model,
                gen_ai_usage_input_tokens=usage.gen_ai_usage_input_tokens,
                gen_ai_usage_output_tokens=usage.gen_ai_usage_output_tokens,
                gen_ai_usage_cache_read_input_tokens=usage.gen_ai_usage_cache_read_input_tokens,
                gen_ai_usage_cache_creation_input_tokens=usage.gen_ai_usage_cache_creation_input_tokens,
                gen_ai_usage_reasoning_output_tokens=usage.gen_ai_usage_reasoning_output_tokens,
                gen_ai_response_finish_reasons=usage.gen_ai_response_finish_reasons,
                cost_usd=usage.cost_usd,
                latency_ms=usage.latency_ms,
                rate_missing=usage.rate_missing,
                graph_usage_key=usage.usage_key,
                graph_usage_num_actions=usage.num_actions if usage.usage_index == 0 else None,
            ).model_dump(mode="json")
            usage_record["graph_usage_key"] = usage.usage_key
            if usage.usage_index == 0:
                usage_record["graph_usage_num_actions"] = usage.num_actions
            existing.append(usage_record)
            recorded_keys.add(usage.usage_key)
            if usage.usage_index == 0:
                model.total_duration_ms = (model.total_duration_ms or 0) + usage.latency_ms
                model.total_num_actions = (model.total_num_actions or 0) + usage.num_actions
        model.token_usage_by_model = existing
        await self._session.flush()

    async def reset_run_usage_read_model(self, run_id: str) -> None:
        """Stage removal of disposable graph usage facts without committing."""
        run_model = await self._session.get(RunModel, run_id)
        if run_model is None:
            return
        existing = list(run_model.token_usage_by_model or [])
        graph_entries = [
            entry for entry in existing if isinstance(entry.get("graph_usage_key"), str)
        ]
        legacy_entries = [
            entry for entry in existing if not isinstance(entry.get("graph_usage_key"), str)
        ]
        graph_index_zero = [
            entry
            for entry in graph_entries
            if str(entry["graph_usage_key"]).rsplit(":", 1)[-1] == "0"
        ]
        run_model.token_usage_by_model = legacy_entries
        run_model.total_duration_ms = max(
            0,
            (run_model.total_duration_ms or 0)
            - sum(int(entry.get("latency_ms", 0)) for entry in graph_index_zero),
        )
        run_model.total_num_actions = max(
            0,
            (run_model.total_num_actions or 0)
            - sum(int(entry.get("graph_usage_num_actions", 0)) for entry in graph_index_zero),
        )
        await self._session.flush()

    async def rebuild_archival_views(
        self,
        run_id: str,
        *,
        batch_size: int,
    ) -> bool:
        """Build and atomically publish one archival generation."""
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        from orchestrator.graph_runtime.store import GRAPH_JSON_ARRAY_ITEMS

        archival_entry_bytes = GRAPH_ARCHIVAL_ENTRY_BYTES
        json_array_items = GRAPH_JSON_ARRAY_ITEMS
        read_contract_revision = GRAPH_READ_CONTRACT_REVISION
        archival_contract_key = ARCHIVAL_READ_CONTRACT_KEY

        target_position = await self.current_position(run_id)
        if target_position == 0:
            return True
        checkpoint = await self._session.get(GraphArchivalViewCheckpointModel, run_id)
        if checkpoint is None:
            checkpoint = GraphArchivalViewCheckpointModel(
                run_id=run_id, position=0, target_position=target_position
            )
            self._session.add(checkpoint)
        elif checkpoint.position == target_position and checkpoint.target_position is None:
            return True
        else:
            checkpoint.target_position = target_position
        await self._session.flush()

        projection = initial_projection()
        from_position = 1
        reduced_position = 0
        while from_position <= target_position:
            events = await self.read_run_projection(
                run_id,
                from_position=from_position,
                limit=min(batch_size, target_position - from_position + 1),
            )
            if not events:
                raise GraphReadModelUnavailable(
                    run_id,
                    "graph_archival_maintenance",
                    "incomplete_authority_batch",
                    current_position=target_position,
                )
            for event in events:
                if event.position > target_position:
                    break
                projection = reduce_event(projection, event, enforce_relationships=True)
                reduced_position = event.position
            from_position = reduced_position + 1
        if reduced_position != target_position:
            raise GraphReadModelUnavailable(
                run_id,
                "graph_archival_maintenance",
                "incomplete_authority_batch",
                current_position=target_position,
            )

        async with self._session.begin_nested():
            await self._session.execute(
                delete(GraphTopologyViewEntryModel).where(
                    GraphTopologyViewEntryModel.run_id == run_id
                )
            )
            await self._session.execute(
                delete(GraphFinalBlockerViewEntryModel).where(
                    GraphFinalBlockerViewEntryModel.run_id == run_id
                )
            )
            await self._session.execute(
                delete(GraphRegionViewEntryModel).where(GraphRegionViewEntryModel.run_id == run_id)
            )
            pending_rows: list[Any] = []

            async def add_batched(row: Any) -> None:
                pending_rows.append(row)
                if len(pending_rows) >= batch_size:
                    self._session.add_all(pending_rows)
                    await self._session.flush()
                    pending_rows.clear()

            async def flush_batch() -> None:
                if pending_rows:
                    self._session.add_all(pending_rows)
                    await self._session.flush()
                    pending_rows.clear()

            for sequence, (entry_kind, entry_id, payload) in enumerate(
                iter_archival_graph_topology_entries(projection, collection_limit=json_array_items),
                start=1,
            ):
                bounded = bound_archival_payload(run_id, "topology", payload)
                await add_batched(
                    GraphTopologyViewEntryModel(
                        run_id=run_id,
                        sequence=sequence,
                        entry_kind=entry_kind,
                        entry_id=entry_id,
                        payload=bounded,
                        payload_bytes=len(canonical_json_bytes(bounded)),
                    )
                )
            await flush_batch()

            for sequence, blocker in enumerate(
                iter_archival_final_invariant_blockers(
                    [], projection, collection_limit=json_array_items
                ),
                start=1,
            ):
                payload = dict(blocker)
                bounded = bound_archival_payload(run_id, "final_blockers", payload)
                raw_region_id = payload.get("task_region_id")
                region_id = str(raw_region_id) if isinstance(raw_region_id, str) else None
                await add_batched(
                    GraphFinalBlockerViewEntryModel(
                        run_id=run_id,
                        sequence=sequence,
                        task_region_id=region_id,
                        payload=bounded,
                        payload_bytes=len(canonical_json_bytes(bounded)),
                    )
                )
            await flush_batch()

            task_states = task_states_view(projection)
            snapshot_authority = task_region_snapshot_authority_view(projection)
            task_region_ids = sorted(str(region_id) for region_id in task_states)
            task_index = 0
            blocker_region_page: list[str] = []
            blocker_region_index = 0
            blocker_region_after: str | None = None
            blocker_regions_exhausted = False
            region_sequence = 0
            while True:
                if (
                    blocker_region_index >= len(blocker_region_page)
                    and not blocker_regions_exhausted
                ):
                    stmt = (
                        select(GraphFinalBlockerViewEntryModel.task_region_id)
                        .where(GraphFinalBlockerViewEntryModel.run_id == run_id)
                        .where(GraphFinalBlockerViewEntryModel.task_region_id.is_not(None))
                        .distinct()
                        .order_by(GraphFinalBlockerViewEntryModel.task_region_id)
                        .limit(batch_size)
                    )
                    if blocker_region_after is not None:
                        stmt = stmt.where(
                            GraphFinalBlockerViewEntryModel.task_region_id > blocker_region_after
                        )
                    blocker_region_page = [
                        str(value) for value in (await self._session.scalars(stmt)).all()
                    ]
                    blocker_region_index = 0
                    if blocker_region_page:
                        blocker_region_after = blocker_region_page[-1]
                    else:
                        blocker_regions_exhausted = True
                task_region_id = (
                    task_region_ids[task_index] if task_index < len(task_region_ids) else None
                )
                blocker_region_id = (
                    blocker_region_page[blocker_region_index]
                    if blocker_region_index < len(blocker_region_page)
                    else None
                )
                if task_region_id is None and blocker_region_id is None:
                    if blocker_regions_exhausted:
                        break
                    continue
                if blocker_region_id is None or (
                    task_region_id is not None and task_region_id < blocker_region_id
                ):
                    assert task_region_id is not None
                    region_id = task_region_id
                    task_index += 1
                elif task_region_id is None or blocker_region_id < task_region_id:
                    region_id = blocker_region_id
                    blocker_region_index += 1
                else:
                    assert task_region_id is not None
                    region_id = task_region_id
                    task_index += 1
                    blocker_region_index += 1

                blocker_count = int(
                    await self._session.scalar(
                        select(func.count())
                        .select_from(GraphFinalBlockerViewEntryModel)
                        .where(GraphFinalBlockerViewEntryModel.run_id == run_id)
                        .where(GraphFinalBlockerViewEntryModel.task_region_id == region_id)
                    )
                    or 0
                )
                payload_size = json_utf8_byte_length(GraphFinalBlockerViewEntryModel.payload)
                result = await self._session.execute(
                    select(
                        GraphFinalBlockerViewEntryModel.sequence,
                        payload_size.label("payload_size"),
                        case(
                            (
                                payload_size <= archival_entry_bytes,
                                GraphFinalBlockerViewEntryModel.payload,
                            ),
                            else_=None,
                        ).label("bounded_payload"),
                    )
                    .where(GraphFinalBlockerViewEntryModel.run_id == run_id)
                    .where(GraphFinalBlockerViewEntryModel.task_region_id == region_id)
                    .order_by(GraphFinalBlockerViewEntryModel.sequence)
                    .limit(json_array_items)
                )
                retained: list[dict[str, Any]] = []
                retained_sequences: list[int] = []
                for blocker_row in result:
                    if blocker_row.bounded_payload is None:
                        raise GraphReadModelUnavailable(
                            run_id,
                            "regions",
                            "nested_blocker_exceeds_byte_cap",
                            current_position=target_position,
                        )
                    raw_payload = blocker_row.bounded_payload
                    try:
                        decoded = (
                            json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                        )
                    except json.JSONDecodeError as exc:
                        raise GraphReadModelUnavailable(
                            run_id,
                            "regions",
                            "malformed_nested_blocker_payload",
                            current_position=target_position,
                        ) from exc
                    if not isinstance(decoded, dict):
                        raise GraphReadModelUnavailable(
                            run_id,
                            "regions",
                            "malformed_nested_blocker_payload",
                            current_position=target_position,
                        )
                    retained.append(dict(cast(dict[str, Any], decoded)))
                    retained_sequences.append(int(blocker_row.sequence))
                bounded = bound_archival_payload(
                    run_id,
                    "regions",
                    {
                        "task_region_id": region_id,
                        "state": str(task_states.get(region_id, "blocked")),
                        "blockers": retained,
                        **region_snapshot_representation(snapshot_authority.get(region_id)),
                    },
                )
                if blocker_count > len(retained):
                    contract = bounded.setdefault(
                        archival_contract_key,
                        {"revision": read_contract_revision, "partial": True, "fields": {}},
                    )
                    contract.setdefault("fields", {})["$.blockers"] = {
                        "revision": read_contract_revision,
                        "owner": "regions",
                        "truncated": True,
                        "total_known": blocker_count,
                        "next_cursor": retained_sequences[-1] if retained_sequences else 0,
                        "original_bytes": None,
                        "sha256": None,
                    }
                    contract["partial"] = True
                region_sequence += 1
                await add_batched(
                    GraphRegionViewEntryModel(
                        run_id=run_id,
                        sequence=region_sequence,
                        task_region_id=region_id,
                        payload=bounded,
                        payload_bytes=len(canonical_json_bytes(bounded)),
                    )
                )
            await flush_batch()
            checkpoint.position = target_position
            checkpoint.target_position = None
            await self._session.flush()
        return True

    async def current_position(self, run_id: str) -> int:
        from orchestrator.graph_runtime.store import graph_aggregate_id

        value = await self._session.scalar(
            select(func.max(EventV2Model.version)).where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id)
            )
        )
        return int(value or 0)

    async def read_run_projection(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        # Share bounded projection owner extraction with runtime rebuilds.
        from orchestrator.graph_runtime.store import GraphEventStore

        return await GraphEventStore(self._session).read_run_projection(
            run_id, from_position=from_position, limit=limit
        )
