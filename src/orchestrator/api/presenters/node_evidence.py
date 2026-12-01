"""API-owned bounded presenters for node detail and file-state evidence views.

The adapters in this module normalize event and maintained-summary inputs into
the same bounded response construction. Query and persistence behavior remains
with the runtime store and route handlers.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from hashlib import sha256
from typing import Any, Literal, TypedDict, cast

from orchestrator.api.presenters.graph import read_page_metadata, route_metadata_cursor
from orchestrator.api.schemas.graph import (
    FileStateBoundaryResponse,
    FileStateDiffSummaryResponse,
    FileStateGatekeeperVerdictResponse,
    FileStateNodeReportResponse,
    FileStatePathResponse,
    FileStateReportResponse,
    GraphEventResponse,
    GraphReadPageMetadataResponse,
    NodeDetailResponse,
)
from orchestrator.graph import (
    EventEnvelope,
    FileStateRecord,
    inline_recorded_file_state_paths,
    build_projection,
    check_command_reference,
    last_deferred_reasons_view,
    node_base_snapshot_selections_view,
    node_contract_summary,
    node_payload_view,
    project_gatekeeper_report,
    project_leases,
    project_node_metadata,
    project_node_states,
    region_snapshot_representation,
    task_region_snapshot_authority_view,
    usage_metrics_view,
)
from orchestrator.graph_runtime import (
    GRAPH_READ_CONTRACTS,
    bound_graph_json,
    bound_node_detail_owner,
)
from orchestrator.graph_runtime.store import (
    GraphNodeDetailSummary,
    MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY,
)


class _BoundedPayloadMetadata(TypedDict):
    truncated: bool
    original_bytes: int | None
    sha256: str | None


def _event_to_response(
    event: EventEnvelope,
    *,
    payload_mode: Literal["full", "summary"] = "full",
) -> GraphEventResponse:
    payload, metadata = _bounded_rendered_payload(
        _graph_event_payload(event, payload_mode=payload_mode),
        contract_key="events_full" if payload_mode == "full" else "events_summary",
    )
    return GraphEventResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        run_id=event.run_id,
        position=event.position,
        timestamp=event.timestamp.isoformat(),
        payload=payload,
        payload_truncated=metadata["truncated"],
        payload_original_bytes=metadata["original_bytes"],
        payload_sha256=metadata["sha256"],
    )


def _bounded_rendered_payload(
    payload: dict[str, Any],
    *,
    contract_key: Literal["events_summary", "events_full"],
) -> tuple[dict[str, Any], _BoundedPayloadMetadata]:
    contract = GRAPH_READ_CONTRACTS[contract_key]
    result = bound_graph_json(payload, contract.budget)
    bounded = cast(dict[str, Any], result["value"])
    rendered_cap = contract.budget.rendered_payload_byte_cap or 16_384
    rendered = json.dumps(
        bounded,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    if len(rendered) <= rendered_cap:
        return bounded, {
            "truncated": result["truncated"] is True,
            "original_bytes": result["original_bytes"]
            if isinstance(result["original_bytes"], int)
            else None,
            "sha256": result["sha256"] if isinstance(result["sha256"], str) else None,
        }
    original = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    identity_keys = (
        "candidate_id",
        "candidate_id_hashed",
        "candidate_id_original_chars",
        "candidate_id_original_bytes",
        "candidate_id_sha256",
        "node_id",
        "verifier_node_id",
        "patch_id",
        "record_id",
    )
    return {key: bounded[key] for key in identity_keys if key in bounded}, {
        "truncated": True,
        "original_bytes": len(original),
        "sha256": sha256(original).hexdigest(),
    }


def _graph_event_payload(
    event: EventEnvelope,
    *,
    payload_mode: Literal["full", "summary"],
) -> dict[str, Any]:
    from orchestrator.api.routers.graph import graph_event_payload

    return graph_event_payload(event, payload_mode=payload_mode)


def _contains_partial_graph_contract(value: Any) -> bool:
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        if mapping.get("truncated") is True:
            return True
        contract = mapping.get("_graph_read_contract")
        if isinstance(contract, dict):
            typed_contract = cast(dict[str, Any], contract)
            if typed_contract.get("partial") is True or typed_contract.get("truncated") is True:
                return True
        return any(_contains_partial_graph_contract(item) for item in mapping.values())
    if isinstance(value, list):
        return any(_contains_partial_graph_contract(item) for item in cast(list[Any], value))
    return False


def _payload_has_node_value(value: Any, node_id: str) -> bool:
    if value == node_id:
        return True
    if isinstance(value, dict):
        return any(
            _payload_has_node_value(v, node_id) for v in cast(dict[str, Any], value).values()
        )
    if isinstance(value, (list, tuple)):
        return any(_payload_has_node_value(item, node_id) for item in cast(list[Any], value))
    return False


def _node_events_filter(event: EventEnvelope, node_id: str) -> bool:
    return _payload_has_node_value(event.payload, node_id)


def _pick_output_records(events: list[EventEnvelope], node_id: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for event in events:
        if event.event_type != "output_record_accepted":
            continue
        payload = event.payload
        if not isinstance(payload.get("record_kind"), str):
            continue
        if payload.get("record_kind") == "file_state":
            continue
        if payload.get("producer_node_id") != node_id:
            continue
        records.append(dict(payload))
    return records


def _pick_file_state_records(events: list[EventEnvelope], node_id: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for event in events:
        if event.event_type != "file_state_accepted":
            continue
        payload = event.payload
        if payload.get("producer_node_id") != node_id:
            continue
        canonical = FileStateRecord.model_validate(
            inline_recorded_file_state_paths(dict(payload), events)
        )
        record = canonical.model_dump(mode="json", by_alias=True)
        # Compatibility collections are response-only derived views. The
        # durable event and projection continue to own each path exactly once.
        for name in (
            "tracked",
            "untracked",
            "ignored",
            "external",
            "classifications",
            "residue",
            "rejected_paths",
        ):
            entries: list[dict[str, Any]] = []
            for entry in cast(list[Any], getattr(canonical, name)):
                serialized = entry.model_dump(mode="json")
                if name in {"tracked", "untracked", "ignored"} and serialized.get("source") == name:
                    serialized.pop("source")
                entries.append(serialized)
            record[name] = entries
        record["classification_summary"] = _classification_summary(record)
        records.append(record)
    return records


def _classification_summary(record: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "verdict": record.get("verdict"),
        "total_paths": 0,
        "needs_gatekeeper": 0,
        "classifications": {},
    }
    class_counts: dict[str, int] = {}
    keys = (
        ("paths",)
        if isinstance(record.get("paths"), list)
        else (
            "tracked",
            "untracked",
            "ignored",
            "external",
            "classifications",
            "residue",
        )
    )
    for key in keys:
        entries = record.get(key)
        if not isinstance(entries, list):
            continue
        summary[key] = len(cast(list[Any], entries))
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
    rejected_paths = record.get("rejected_paths")
    if not isinstance(record.get("paths"), list) and isinstance(rejected_paths, list):
        rejected_count = len(cast(list[Any], rejected_paths))
        summary["rejected_paths"] = rejected_count
        summary["total_paths"] = int(summary["total_paths"]) + rejected_count
    summary["classifications"] = class_counts
    return summary


def _path_text(entry: dict[str, Any]) -> str | None:
    path = entry.get("path")
    return path if isinstance(path, str) else None


def _iter_record_path_entries(record: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Yield producer source entries without copying or globally deduplicating them."""
    for key in (
        "paths",
        "classifications",
        "residue",
        "tracked",
        "untracked",
        "ignored",
        "external",
    ):
        raw_entries = record.get(key)
        if not isinstance(raw_entries, list):
            continue
        for raw_entry in cast(list[Any], raw_entries):
            if not isinstance(raw_entry, dict):
                continue
            yield cast(dict[str, Any], raw_entry)


def _rejected_path_entries(
    record: dict[str, Any], path_limit: int
) -> tuple[list[FileStatePathResponse], int]:
    raw_entries = record.get("rejected_paths")
    if not isinstance(raw_entries, list):
        paths = record.get("paths")
        raw_entries = (
            [
                entry
                for raw_entry in cast(list[Any], paths)
                if isinstance(raw_entry, dict)
                for entry in [cast(dict[str, Any], raw_entry)]
                if entry.get("rejected") is True
            ]
            if isinstance(paths, list)
            else None
        )
    if not isinstance(raw_entries, list):
        return [], 0
    entries: list[FileStatePathResponse] = []
    total = 0
    for raw_entry in cast(list[Any], raw_entries):
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        path = _path_text(entry)
        if path is None:
            continue
        total += 1
        if len(entries) >= path_limit:
            continue
        reason = entry.get("reason") or entry.get("matched_rule") or entry.get("policy")
        entries.append(
            FileStatePathResponse(
                path=path,
                classification=cast(str | None, entry.get("classification")),
                reason=cast(str | None, reason),
                source=cast(str | None, entry.get("source")),
                matched_rule=cast(str | None, entry.get("matched_rule")),
                needs_gatekeeper=entry.get("needs_gatekeeper") is True,
            )
        )
    return entries, total


def _gatekeeper_verdicts_by_record(
    events: list[EventEnvelope],
    path_limit: int,
) -> tuple[
    dict[str, list[FileStateGatekeeperVerdictResponse]],
    dict[str, int],
    dict[str, bool],
]:
    """Accumulate bounded verdict output with exact loaded-source metadata."""
    by_record: dict[str, list[FileStateGatekeeperVerdictResponse]] = {}
    source_totals: dict[str, int] = {}
    truncated: dict[str, bool] = {}
    for event in events:
        if event.event_type != "gatekeeper_verdict_recorded":
            continue
        record_id = event.payload.get("file_state_record_id")
        verdicts = event.payload.get("verdicts")
        if not isinstance(record_id, str) or not isinstance(verdicts, list):
            continue
        for raw_verdict in cast(list[Any], verdicts):
            if not isinstance(raw_verdict, dict):
                continue
            verdict = cast(dict[str, Any], raw_verdict)
            path = verdict.get("path")
            if not isinstance(path, str):
                continue
            source_totals[record_id] = source_totals.get(record_id, 0) + 1
            classification = cast(str | None, verdict.get("classification"))
            retained = by_record.setdefault(record_id, [])
            if len(retained) >= path_limit:
                truncated[record_id] = True
                continue
            retained.append(
                FileStateGatekeeperVerdictResponse(
                    path=path,
                    verdict="reject" if classification == "secret" else "allow",
                    classification=classification,
                    rationale=cast(str | None, verdict.get("rationale")),
                    confidence=cast(float | None, verdict.get("confidence")),
                    model_id=cast(str | None, verdict.get("model_id")),
                )
            )
    return by_record, source_totals, truncated


def _snapshot_type(record: dict[str, Any]) -> str:
    git = record.get("git")
    if isinstance(git, dict) and isinstance(cast(dict[str, Any], git).get("commit_sha"), str):
        return "git_commit"
    return "manifest"


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _diff_summary(
    record: dict[str, Any],
) -> FileStateDiffSummaryResponse | None:
    if _snapshot_type(record) != "git_commit":
        return None
    raw_summary: Any = record.get("diff_summary")
    git = record.get("git")
    if raw_summary is None and isinstance(git, dict):
        raw_summary = cast(dict[str, Any], git).get("diff_summary")
    if isinstance(raw_summary, dict):
        summary = cast(dict[str, Any], raw_summary)
        files_changed = _optional_int(summary.get("files_changed"))
        if files_changed is None:
            return None
        return FileStateDiffSummaryResponse(
            files_changed=files_changed,
            additions=_optional_int(summary.get("additions")),
            deletions=_optional_int(summary.get("deletions")),
        )
    return None


def _file_state_boundary_response(
    record: dict[str, Any],
    gatekeeper_verdicts: dict[str, list[FileStateGatekeeperVerdictResponse]],
    gatekeeper_verdict_source_totals: dict[str, int],
    gatekeeper_verdicts_omitted: dict[str, bool],
    path_limit: int,
    gatekeeper_fact_count: int,
    gatekeeper_facts_truncated: bool,
) -> FileStateBoundaryResponse | None:
    record_id = record.get("record_id")
    snapshot_id = record.get("snapshot_id")
    if not isinstance(record_id, str) or not isinstance(snapshot_id, str):
        return None

    counts: dict[str, int] = {}
    captured_paths: list[FileStatePathResponse] = []
    captured_source_entries_total = 0
    # This set is bounded by ``path_limit`` because paths after the response
    # list reaches its cap cannot affect retained first-occurrence output.
    retained_paths: set[str] = set()
    retained_entries: list[dict[str, Any]] = []
    captured_paths_truncated = False
    for entry in _iter_record_path_entries(record):
        path = _path_text(entry)
        if path is None:
            continue
        captured_source_entries_total += 1
        if path in retained_paths:
            continue
        if len(retained_entries) >= path_limit:
            captured_paths_truncated = True
            continue
        retained_paths.add(path)
        retained_entries.append(entry)

    stored_source_total = record.get("_captured_source_entries_total")
    if isinstance(stored_source_total, int) and stored_source_total >= 0:
        captured_source_entries_total = stored_source_total
        if stored_source_total > len(retained_entries):
            captured_paths_truncated = True

    # Keep only residue overrides for paths already retained above; this map
    # is consequently bounded by ``path_limit`` too.
    bounded_residue_by_path: dict[str, dict[str, Any]] = {}
    raw_residue = record.get("residue")
    if not isinstance(raw_residue, list):
        paths = record.get("paths")
        derived_residue: list[dict[str, Any]] = []
        if isinstance(paths, list):
            for raw_entry in cast(list[Any], paths):
                if not isinstance(raw_entry, dict):
                    continue
                entry = cast(dict[str, Any], raw_entry)
                if (
                    entry.get("source") in {"untracked", "ignored"}
                    or entry.get("classification") == "external_artifact"
                ):
                    derived_residue.append(entry)
        raw_residue = derived_residue
    for raw_entry in cast(list[Any], raw_residue):
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        path = _path_text(entry)
        if path in retained_paths and path not in bounded_residue_by_path:
            bounded_residue_by_path[path] = entry
    verdicts_by_path = {
        verdict.path: verdict
        for verdict in gatekeeper_verdicts.get(record_id, [])
        if verdict.path in retained_paths
    }
    for entry in retained_entries:
        path = _path_text(entry)
        if path is None:
            continue
        residue = bounded_residue_by_path.get(path, {})
        gatekeeper_verdict = verdicts_by_path.get(path)
        classification = (
            gatekeeper_verdict.classification
            if gatekeeper_verdict is not None and gatekeeper_verdict.classification is not None
            else residue.get("classification", entry.get("classification"))
        )
        if isinstance(classification, str):
            counts[classification] = counts.get(classification, 0) + 1
        captured_paths.append(
            FileStatePathResponse(
                path=path,
                classification=cast(str | None, classification),
                reason=cast(str | None, entry.get("reason")),
                source=cast(str | None, residue.get("source", entry.get("source"))),
                matched_rule=cast(
                    str | None,
                    (
                        f"gatekeeper:{gatekeeper_verdict.model_id}"
                        if gatekeeper_verdict is not None
                        and gatekeeper_verdict.model_id is not None
                        else residue.get("matched_rule", entry.get("matched_rule"))
                    ),
                ),
                needs_gatekeeper=residue.get("needs_gatekeeper", entry.get("needs_gatekeeper"))
                is True,
            )
        )

    stored_classification_counts = record.get("_classification_counts")
    if isinstance(stored_classification_counts, dict):
        counts = {
            str(classification): count
            for classification, count in cast(dict[Any, Any], stored_classification_counts).items()
            if isinstance(classification, str) and isinstance(count, int) and count >= 0
        }

    rejected_paths, rejected_source_entries_total = _rejected_path_entries(record, path_limit)
    raw_rejected_paths = record.get("rejected_paths")
    if isinstance(raw_rejected_paths, list):
        for raw_rejected in cast(list[Any], raw_rejected_paths):
            rejected = cast(dict[str, Any], raw_rejected)
            if isinstance(rejected.get("classification"), str):
                classification = cast(str, rejected["classification"])
                counts[classification] = counts.get(classification, 0) + 1
    all_verdicts = gatekeeper_verdicts.get(record_id, [])
    verdicts_truncated = gatekeeper_facts_truncated or gatekeeper_verdicts_omitted.get(
        record_id, False
    )

    diff_summary = _diff_summary(record)
    return FileStateBoundaryResponse(
        record_id=record_id,
        node_id=cast(str | None, record.get("producer_node_id")),
        snapshot_id=snapshot_id,
        snapshot_type=_snapshot_type(record),
        verdict=cast(str | None, record.get("verdict")),
        classification_counts={key: counts[key] for key in sorted(counts)},
        captured_paths=captured_paths,
        captured_source_entries_total=captured_source_entries_total,
        captured_paths_truncated=captured_paths_truncated,
        rejected_paths=rejected_paths,
        rejected_source_entries_total=rejected_source_entries_total,
        rejected_paths_truncated=rejected_source_entries_total > len(rejected_paths),
        gatekeeper_verdicts=all_verdicts,
        gatekeeper_verdicts_total=(
            None
            if gatekeeper_facts_truncated
            else gatekeeper_verdict_source_totals.get(record_id, 0)
        ),
        gatekeeper_verdicts_truncated=verdicts_truncated,
        gatekeeper_facts_total=gatekeeper_fact_count,
        gatekeeper_facts_truncated=gatekeeper_facts_truncated,
        diff_summary=diff_summary,
        diff_summary_available=diff_summary is not None,
    )


def build_file_state_report_response(
    run_id: str,
    events: list[EventEnvelope],
    *,
    from_position: int,
    has_more: bool,
    path_limit: int,
    gatekeeper_fact_counts: dict[str, int],
    orphan_gatekeeper_fact_count: int,
    boundary_event_count: int,
    next_position: int | None,
) -> FileStateReportResponse:
    gatekeeper_metrics_truncated = any(
        count > MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY
        for count in gatekeeper_fact_counts.values()
    )
    if not events:
        return FileStateReportResponse(
            run_id=run_id,
            event_count=boundary_event_count,
            from_position=from_position,
            has_more=False,
            next_position=None,
            path_limit=path_limit,
            nodes=[],
            gatekeeper_metrics_truncated=gatekeeper_metrics_truncated,
            orphan_gatekeeper_fact_count=orphan_gatekeeper_fact_count,
            gatekeeper=None,
        )

    gatekeeper_report = project_gatekeeper_report(events).get(run_id)
    (
        gatekeeper_verdicts,
        gatekeeper_verdict_source_totals,
        gatekeeper_verdicts_omitted,
    ) = _gatekeeper_verdicts_by_record(events, path_limit)
    by_node: dict[str, list[FileStateBoundaryResponse]] = {}
    for event in events:
        if event.event_type != "file_state_accepted":
            continue
        boundary = _file_state_boundary_response(
            dict(event.payload),
            gatekeeper_verdicts,
            gatekeeper_verdict_source_totals,
            gatekeeper_verdicts_omitted,
            path_limit,
            gatekeeper_fact_counts.get(str(event.payload.get("record_id")), 0),
            gatekeeper_fact_counts.get(str(event.payload.get("record_id")), 0)
            > MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY,
        )
        if boundary is None:
            continue
        node_id = boundary.node_id or "unknown"
        by_node.setdefault(node_id, []).append(boundary)

    return FileStateReportResponse(
        run_id=run_id,
        event_count=boundary_event_count,
        from_position=from_position,
        has_more=has_more,
        next_position=next_position if has_more else None,
        path_limit=path_limit,
        gatekeeper_metrics_truncated=gatekeeper_metrics_truncated,
        orphan_gatekeeper_fact_count=orphan_gatekeeper_fact_count,
        nodes=[
            FileStateNodeReportResponse(node_id=node_id, boundaries=boundaries)
            for node_id, boundaries in sorted(by_node.items())
        ],
        gatekeeper=gatekeeper_report,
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


def _active_lease_for_node(
    leases: dict[str, dict[str, Any]], node_id: str
) -> dict[str, Any] | None:
    active: dict[str, Any] | None = None
    for lease in leases.values():
        if lease.get("node_id") != node_id:
            continue
        if lease.get("state") == "active":
            return dict(lease)
        if active is None:
            active = dict(lease)
    return active


def build_node_detail_response(
    run_id: str,
    node_id: str,
    events: list[EventEnvelope],
    *,
    payload_mode: Literal["full", "summary"] = "full",
) -> NodeDetailResponse | None:
    node_events = [event for event in events if _node_events_filter(event, node_id)]
    if not node_events:
        return None

    # Fold once and reuse across every view below.
    projection = build_projection(events)
    node_states = project_node_states(events, projection=projection)
    node_metadata = project_node_metadata(events, projection=projection)
    leases = project_leases(events, projection=projection)
    state = node_states.get(node_id)
    metadata = node_metadata.get(node_id, {})
    output_records = _pick_output_records(events, node_id)
    file_state_records = _pick_file_state_records(events, node_id)
    active_lease = _active_lease_for_node(leases, node_id)
    selection = node_base_snapshot_selections_view(projection).get(node_id)
    task_region_id = cast(str | None, metadata.get("task_region_id"))
    region_authority = task_region_snapshot_authority_view(projection).get(task_region_id or "")
    callback_history = [event for event in node_events if _is_callback_history_event(event)]
    semantic_fields = _node_semantic_fields(
        node_payload_view(projection, node_id) or {},
        state=state,
        readiness_reason=last_deferred_reasons_view(projection).get(node_id),
        prompt_summary=_latest_prompt_summary(node_events),
        usage=usage_metrics_view(projection),
        kind=cast(str | None, metadata.get("kind")),
        node_id=node_id,
    )

    return NodeDetailResponse(
        run_id=run_id,
        node_id=node_id,
        kind=cast(str | None, metadata.get("kind")),
        role=cast(str | None, metadata.get("role")),
        state=state,
        task_region_id=task_region_id,
        base_snapshot_selection=selection,
        resolved_base_snapshot_id=(
            cast(str, active_lease["base_snapshot_id"])
            if active_lease is not None and isinstance(active_lease.get("base_snapshot_id"), str)
            else None
        ),
        snapshot_authority=(
            region_snapshot_representation(region_authority)
            if region_authority is not None
            else None
        ),
        contract=cast(dict[str, Any] | None, metadata.get("contract")),
        resource_claims=cast(list[dict[str, Any]], metadata.get("resource_claims", [])),
        allowed_actions=cast(list[str], metadata.get("allowed_actions", [])),
        preconditions=cast(list[str], metadata.get("preconditions", [])),
        command_definition=cast(dict[str, Any] | None, metadata.get("command_definition")),
        input_ports=cast(dict[str, list[str]], metadata.get("input_ports", {})),
        output_records=output_records,
        file_state_records=file_state_records,
        active_lease=active_lease,
        callback_history=[
            _event_to_response(event, payload_mode=payload_mode) for event in callback_history
        ],
        events=[_event_to_response(event, payload_mode=payload_mode) for event in node_events],
        prompt_summary=_latest_prompt_summary(node_events),
        **semantic_fields,
    )


def _latest_prompt_summary(events: list[EventEnvelope]) -> dict[str, Any] | None:
    for event in reversed(events):
        prompt_summary = event.payload.get("prompt_summary")
        if isinstance(prompt_summary, dict):
            return dict(cast(dict[str, Any], prompt_summary))
    return None


def build_node_detail_response_from_summary(
    summary: GraphNodeDetailSummary,
    *,
    full_events: list[EventEnvelope] | None = None,
) -> NodeDetailResponse:
    controls = _node_detail_controls_from_summary(summary)
    response_events = [GraphEventResponse(**event) for event in summary.events]
    callback_history = [GraphEventResponse(**event) for event in summary.callback_history]
    input_ports = summary.input_ports
    output_records = summary.output_records
    file_state_records = summary.file_state_records
    active_lease = summary.active_lease
    prompt_summary = summary.prompt_summary
    candidate_collections: Any = (
        summary.read_contract.get("collections", {}) if summary.read_contract is not None else {}
    )
    if full_events is not None:
        persisted_collections = (
            dict(cast(dict[str, Any], candidate_collections))
            if isinstance(candidate_collections, dict)
            else {}
        )
        response_events = _full_node_event_responses(summary.events, full_events)
        callback_history = _full_node_event_responses(summary.callback_history, full_events)
        bounded_owner, candidate_collections = bound_node_detail_owner(
            {
                "input_ports": summary.input_ports,
                "output_records": _pick_output_records(full_events, summary.node_id),
                "file_state_records": _pick_file_state_records(full_events, summary.node_id),
                "leases": summary.leases,
                "active_lease": summary.active_lease,
                "callback_history": [event.model_dump(mode="json") for event in callback_history],
                "events": [event.model_dump(mode="json") for event in response_events],
                "prompt_summary": summary.prompt_summary,
            }
        )
        # Full mode hydrates the compact retained event window rather than
        # replaying the whole history.  Repacking that window must not erase
        # the persisted continuation facts for the complete collection.
        bounded_collections = cast(dict[str, Any], candidate_collections)
        for name in ("events", "callback_history"):
            persisted = persisted_collections.get(name)
            if isinstance(persisted, dict):
                persisted_metadata = cast(dict[str, Any], persisted)
                if persisted_metadata.get("truncated") is True:
                    bounded_collections[name] = persisted_metadata
        input_ports = cast(dict[str, list[str]], bounded_owner["input_ports"])
        output_records = cast(list[dict[str, Any]], bounded_owner["output_records"])
        file_state_records = cast(list[dict[str, Any]], bounded_owner["file_state_records"])
        active_lease = cast(dict[str, Any] | None, bounded_owner["active_lease"])
        callback_history = [
            GraphEventResponse(**event)
            for event in cast(list[dict[str, Any]], bounded_owner["callback_history"])
        ]
        response_events = [
            GraphEventResponse(**event)
            for event in cast(list[dict[str, Any]], bounded_owner["events"])
        ]
        prompt_summary = cast(dict[str, Any] | None, bounded_owner["prompt_summary"])
    raw_collections = (
        cast(dict[str, Any], candidate_collections)
        if isinstance(candidate_collections, dict)
        else {}
    )
    collection_meta: dict[str, GraphReadPageMetadataResponse] = {}
    for name, raw in raw_collections.items():
        item = read_page_metadata(raw)
        if item is not None:
            collection_meta[name] = item
    truncated = any(item.truncated for item in collection_meta.values()) or any(
        _contains_partial_graph_contract(value)
        for value in (output_records, file_state_records, callback_history, response_events)
    )
    next_cursor = route_metadata_cursor(collection_meta)
    semantic_fields = _node_semantic_fields(
        summary.semantic_contract,
        state=summary.state,
        readiness_reason=summary.readiness_reason,
        prompt_summary=prompt_summary,
        usage=summary.usage_summary,
        kind=summary.kind,
        node_id=summary.node_id,
    )
    return NodeDetailResponse(
        run_id=summary.run_id,
        node_id=summary.node_id,
        kind=summary.kind,
        role=summary.role,
        state=summary.state,
        task_region_id=summary.task_region_id,
        base_snapshot_selection=_snapshot_selection_from_compact_events(summary.events),
        resolved_base_snapshot_id=(
            cast(str, active_lease["base_snapshot_id"])
            if active_lease is not None and isinstance(active_lease.get("base_snapshot_id"), str)
            else None
        ),
        snapshot_authority=(
            dict(summary.snapshot_authority) if summary.snapshot_authority is not None else None
        ),
        contract=node_contract_summary(summary.kind, summary.role),
        resource_claims=controls["resource_claims"],
        allowed_actions=controls["allowed_actions"],
        preconditions=controls["preconditions"],
        command_definition=controls["command_definition"],
        input_ports=input_ports,
        output_records=output_records,
        file_state_records=file_state_records,
        active_lease=active_lease,
        callback_history=callback_history,
        events=response_events,
        prompt_summary=prompt_summary,
        **semantic_fields,
        truncated=truncated,
        total_known=max((item.total_known for item in collection_meta.values()), default=0),
        next_cursor=next_cursor,
        collection_meta=collection_meta,
    )


def _node_semantic_fields(
    payload: dict[str, Any],
    *,
    state: str | None,
    readiness_reason: str | None,
    prompt_summary: dict[str, Any] | None,
    usage: Mapping[str, object],
    kind: str | None,
    node_id: str,
) -> dict[str, Any]:
    declared_artifacts: list[dict[str, Any]] = []
    schema_id = payload.get("semantic_schema_id")
    if isinstance(schema_id, str):
        artifact: dict[str, Any] = {"schema_id": schema_id}
        version = payload.get("semantic_schema_version")
        if isinstance(version, int):
            artifact["schema_version"] = version
        declared_artifacts.append(artifact)
    outputs = payload.get("outputs")
    if isinstance(outputs, list):
        for output in cast(list[Any], outputs):
            if isinstance(output, dict):
                declared_artifacts.append(dict(cast(dict[str, Any], output)))
    batch_ids: list[str] = []
    batch_id = payload.get("declared_batch_id")
    if isinstance(batch_id, str):
        batch_ids.append(batch_id)
    raw_batch_ids = payload.get("declared_batch_ids")
    if isinstance(raw_batch_ids, list):
        typed_batch_ids = cast(list[Any], raw_batch_ids)
        batch_ids.extend(str(value) for value in typed_batch_ids if isinstance(value, str))
    deterministic_checks: list[dict[str, Any]] = []
    check_fact: dict[str, Any] = {}
    for source, destination in (
        ("command_binding", "command_binding"),
        ("hidden_oracle_command", "command"),
    ):
        value = payload.get(source)
        if isinstance(value, str):
            check_fact[destination] = value
    command_definition = payload.get("command_definition")
    if isinstance(command_definition, dict):
        check_fact["command_definition"] = dict(cast(dict[str, Any], command_definition))
    if check_fact:
        deterministic_checks.append(check_fact)
    verifier_obligations: list[str | dict[str, Any]] = []
    rubric = payload.get("rubric")
    if isinstance(rubric, list):
        typed_rubric = cast(list[Any], rubric)
        verifier_obligations.extend(
            str(value) if isinstance(value, str) else dict(cast(dict[str, Any], value))
            for value in typed_rubric
            if isinstance(value, (str, dict))
        )
    node_tokens = usage.get("tokens_by_node")
    if isinstance(node_tokens, dict):
        tokens = int(cast(dict[str, Any], node_tokens).get(node_id, 0))
        action_kinds = cast(dict[str, Any], usage.get("action_count_by_node_kind", {}))
        latency_kinds = cast(dict[str, Any], usage.get("latency_ms_by_node_kind", {}))
        usage_summary = {
            "tokens": tokens,
            "actions_for_node_kind": int(action_kinds.get(kind or "", 0)),
            "duration_ms_for_node_kind": int(latency_kinds.get(kind or "", 0)),
        }
    else:
        usage_summary = dict(usage)
    return {
        "semantic_stage": payload.get("semantic_stage"),
        "objective": payload.get("objective"),
        "work_mode": payload.get("work_mode"),
        "scope": payload.get("scope"),
        "bound_requirement_ids": [
            str(value)
            for value in cast(list[Any], payload.get("bound_requirement_ids", []))
            if isinstance(value, str)
        ],
        "correction_reason": payload.get("recovery_reason"),
        "planning_horizon": payload.get("planning_horizon"),
        "declared_artifacts": declared_artifacts,
        "declared_batch_ids": sorted(set(batch_ids)),
        "deterministic_checks": deterministic_checks,
        "verifier_obligations": verifier_obligations,
        "readiness_reason": (readiness_reason if state in {"planned", "blocked"} else state),
        "usage_summary": usage_summary,
        "hydration_summary": prompt_summary,
    }


def _snapshot_selection_from_compact_events(
    events: list[dict[str, Any]],
) -> dict[str, str | None] | None:
    for event in events:
        if event.get("event_type") != "node_created":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        typed_payload = cast(dict[str, Any], payload)
        if not isinstance(typed_payload.get("base_snapshot_selection"), str):
            continue
        return {
            "selection": cast(str, typed_payload["base_snapshot_selection"]),
            "region_id": cast(str | None, typed_payload.get("base_snapshot_region_id")),
            "candidate_id": cast(str | None, typed_payload.get("base_snapshot_candidate_id")),
        }
    return None


def _full_node_event_responses(
    compact_events: list[dict[str, Any]],
    full_events: list[EventEnvelope],
) -> list[GraphEventResponse]:
    full_by_position = {event.position: event for event in full_events}
    responses: list[GraphEventResponse] = []
    for compact_event in compact_events:
        position = compact_event.get("position")
        full_event = full_by_position.get(position) if isinstance(position, int) else None
        if full_event is None:
            responses.append(GraphEventResponse(**compact_event))
        else:
            responses.append(_node_detail_full_event_response(full_event))
    return responses


def _node_detail_full_event_response(event: EventEnvelope) -> GraphEventResponse:
    return GraphEventResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        run_id=event.run_id,
        position=event.position,
        timestamp=event.timestamp.isoformat(),
        payload=_node_detail_full_event_payload(event),
    )


def _node_detail_full_event_payload(event: EventEnvelope) -> dict[str, Any]:
    payload = dict(event.payload)
    if event.event_type in {
        "callback_accepted",
        "output_record_accepted",
        "file_state_accepted",
    }:
        return _compact_node_detail_record_payload(payload)
    return payload


def _compact_node_detail_record_payload(payload: dict[str, Any]) -> dict[str, Any]:
    compact_keys = {
        "accepted_patches",
        "attempt_number",
        "base_snapshot_id",
        "candidate_id",
        "created_at",
        "execution_id",
        "generation",
        "graph_position",
        "idempotency_key",
        "lease_generation",
        "lease_id",
        "new_state",
        "node_id",
        "observed_graph_position",
        "outcome",
        "payload_hash",
        "port",
        "producer_node_id",
        "producer_port",
        "prompt_summary",
        "record_id",
        "record_kind",
        "record_type",
        "reason",
        "rejected_patches",
        "schema",
        "schema_version",
        "snapshot_id",
        "state",
        "task_region_id",
        "verdict",
    }
    compact = {key: value for key, value in payload.items() if key in compact_keys}
    for records_key in ("output_records", "file_state_records"):
        records = payload.get(records_key)
        if isinstance(records, list):
            compact[records_key] = [
                _compact_node_detail_record_payload(cast(dict[str, Any], record))
                for record in cast(list[Any], records)
                if isinstance(record, dict)
            ]
            compact[f"{records_key}_payload_mode"] = "summary"
    nested_payload = payload.get("payload")
    if isinstance(nested_payload, dict):
        compact["payload"] = _compact_node_detail_record_payload(
            cast(dict[str, Any], nested_payload)
        )
    if "value" in payload and _node_detail_record_value_should_be_included(payload):
        compact["value"] = payload["value"]
    return compact


def _node_detail_record_value_should_be_included(payload: dict[str, Any]) -> bool:
    return _node_detail_record_value_is_small_control_payload(
        payload
    ) or _is_verification_report_record_payload(payload)


def _node_detail_record_value_is_small_control_payload(payload: dict[str, Any]) -> bool:
    return payload.get("record_type") in {
        "authority_request_record",
        "decision_request",
    } or payload.get("port") in {
        "authority_request_record",
        "decision_request",
    }


def _is_verification_report_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "verification_report"
        or payload.get("record_kind") == "verification"
        or payload.get("port") == "verification_report"
        or payload.get("schema") == "VerificationReport"
    )


def _compact_event_positions(events: list[dict[str, Any]]) -> list[int]:
    positions: list[int] = []
    seen: set[int] = set()
    for event in events:
        position = event.get("position")
        if not isinstance(position, int) or isinstance(position, bool) or position <= 0:
            continue
        if position in seen:
            continue
        seen.add(position)
        positions.append(position)
    return positions


def _node_detail_controls_from_summary(
    summary: GraphNodeDetailSummary,
) -> dict[str, Any]:
    resource_claims: list[dict[str, Any]] = []
    resource_claims_resolved = False
    allowed_actions: list[str] = []
    preconditions: list[str] = []
    command_definition: dict[str, Any] | None = None

    for event in summary.events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        payload = cast(dict[str, Any], payload)
        if payload.get("node_id") != summary.node_id:
            continue
        event_claims = _resource_claims_from_payload(payload)
        if event_claims is not None:
            resource_claims = event_claims
            resource_claims_resolved = True
        event_allowed_actions = _string_list_from_payload(
            payload,
            "allowed_actions",
        )
        if event_allowed_actions is not None:
            allowed_actions = event_allowed_actions
        event_preconditions = _string_list_from_payload(
            payload,
            "preconditions",
        )
        if event_preconditions is not None:
            preconditions = event_preconditions
        raw_command_definition = payload.get("command_definition")
        if isinstance(raw_command_definition, dict):
            command_definition = dict(cast(dict[str, Any], raw_command_definition))
        elif summary.kind == "check":
            raw_command_reference = check_command_reference(payload)
            if isinstance(raw_command_reference, dict):
                command_definition = dict(cast(dict[str, Any], raw_command_reference))

    if (
        summary.kind == "check"
        and command_definition is not None
        and "has_command_definition" not in preconditions
    ):
        preconditions = [*preconditions, "has_command_definition"]

    if not resource_claims_resolved:
        for lease in summary.leases:
            raw_claims = lease.get("resource_claims")
            if isinstance(raw_claims, list):
                claims = [
                    dict(cast(dict[str, Any], claim))
                    for claim in cast(list[Any], raw_claims)
                    if isinstance(claim, dict)
                ]
                if claims:
                    resource_claims = claims
                    break

    return {
        "resource_claims": resource_claims,
        "allowed_actions": allowed_actions,
        "preconditions": preconditions,
        "command_definition": command_definition,
    }


def _resource_claims_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw_claims = payload["resource_claims"] if "resource_claims" in payload else None
    if not isinstance(raw_claims, list):
        authority = payload.get("authority")
        if isinstance(authority, dict):
            raw_claims = cast(dict[str, Any], authority).get("resource_claims")
    if not isinstance(raw_claims, list):
        return None
    return [
        dict(cast(dict[str, Any], claim))
        for claim in cast(list[Any], raw_claims)
        if isinstance(claim, dict)
    ]


def _string_list_from_payload(payload: dict[str, Any], field: str) -> list[str] | None:
    raw_values = payload[field] if field in payload else None
    if not isinstance(raw_values, list):
        authority = payload.get("authority")
        if isinstance(authority, dict):
            raw_values = cast(dict[str, Any], authority).get(field)
    if not isinstance(raw_values, list):
        return None
    return [value for value in cast(list[Any], raw_values) if isinstance(value, str)]


def present_graph_file_state_report(
    run_id: str,
    events: list[EventEnvelope],
    *,
    from_position: int,
    has_more: bool,
    path_limit: int,
    gatekeeper_fact_counts: dict[str, int],
    orphan_gatekeeper_fact_count: int,
    boundary_event_count: int,
    next_position: int | None,
) -> FileStateReportResponse:
    """Present one bounded file-state/evidence page from normalized events."""
    return build_file_state_report_response(
        run_id,
        events,
        from_position=from_position,
        has_more=has_more,
        path_limit=path_limit,
        gatekeeper_fact_counts=gatekeeper_fact_counts,
        orphan_gatekeeper_fact_count=orphan_gatekeeper_fact_count,
        boundary_event_count=boundary_event_count,
        next_position=next_position,
    )


def present_graph_node_detail(
    run_id: str,
    node_id: str,
    events: list[EventEnvelope],
    *,
    payload_mode: Literal["full", "summary"] = "full",
) -> NodeDetailResponse | None:
    """Present node detail from an offline event adapter."""
    return build_node_detail_response(run_id, node_id, events, payload_mode=payload_mode)


def present_graph_node_detail_from_summary(
    summary: GraphNodeDetailSummary,
    *,
    full_events: list[EventEnvelope] | None = None,
) -> NodeDetailResponse:
    """Present node detail from the maintained bounded summary and optional hydration."""
    return build_node_detail_response_from_summary(summary, full_events=full_events)


def compact_node_detail_event_positions(events: list[dict[str, Any]]) -> list[int]:
    """Return the bounded event positions needed for full node-detail hydration."""
    return _compact_event_positions(events)
