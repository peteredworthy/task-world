"""Bounded graph response presenters."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from hashlib import sha256
from typing import Any, Literal, cast

from orchestrator.api.schemas.graph import (
    AppealDecisionResponse,
    FinalInvariantBlockerResponse,
    GraphReadPageMetadataResponse,
    GraphRegionResponse,
    GraphRegionsResponse,
    DecisionViewResponse,
    LeaseViewEntryResponse,
    LeaseViewResponse,
    GraphTopologyEdgeResponse,
    GraphTopologyNodeResponse,
    GraphTopologyResponse,
    PendingGateDecisionResponse,
    ReviewReadinessResponse,
    SchedulerBlockedNodeResponse,
    SchedulerViewResponse,
    SchedulerViewResponseBody,
)
from orchestrator.graph import (
    EventEnvelope,
    GraphProjection,
    build_projection,
    project_decision_view,
    project_final_invariant_blockers,
    project_graph_topology,
    project_lease_view,
    project_scheduler_view,
    project_task_states,
    region_snapshot_representation,
    task_region_snapshot_authority_view,
)

TopologyKind = Literal["node", "edge"]
TopologyEntry = tuple[TopologyKind, Mapping[str, Any]]
_GRAPH_READ_CONTRACT_KEY = "_graph_read_contract"


def _topology_entries(
    entries: Iterable[TopologyEntry],
) -> list[tuple[TopologyKind, dict[str, Any]]]:
    return [(kind, dict(entry)) for kind, entry in entries]


def present_graph_topology(
    run_id: str,
    entries: Iterable[TopologyEntry],
    *,
    event_count: int,
    cursor: int = 0,
    limit: int | None = None,
    truncated: bool | None = None,
    total_known: int | None = None,
    next_cursor: int | str | None = None,
    partial: bool = False,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
) -> GraphTopologyResponse:
    """Present one bounded topology page from normalized node/edge entries."""
    normalized = _topology_entries(entries)
    if limit is not None:
        page = normalized[cursor : cursor + limit]
        next_cursor = cursor + len(page) if cursor + len(page) < len(normalized) else None
        truncated = next_cursor is not None
        total_known = len(normalized)
    else:
        page = normalized
        if truncated is None:
            truncated = False
        if total_known is None:
            total_known = len(page)

    return GraphTopologyResponse(
        run_id=run_id,
        event_count=event_count,
        nodes=[GraphTopologyNodeResponse(**entry) for kind, entry in page if kind == "node"],
        edges=[GraphTopologyEdgeResponse(**entry) for kind, entry in page if kind == "edge"],
        truncated=truncated,
        total_known=total_known,
        next_cursor=next_cursor,
        partial=partial,
        collection_meta=dict(collection_meta or {}),
    )


def present_graph_regions(
    run_id: str,
    regions: Iterable[Mapping[str, Any]],
    *,
    event_count: int,
    cursor: int = 0,
    limit: int | None = None,
    truncated: bool | None = None,
    total_known: int | None = None,
    next_cursor: int | str | None = None,
    partial: bool = False,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
) -> GraphRegionsResponse:
    """Present one bounded region page from normalized region entries."""
    normalized = [dict(region) for region in regions]
    if limit is not None:
        page = normalized[cursor : cursor + limit]
        next_cursor = cursor + len(page) if cursor + len(page) < len(normalized) else None
        truncated = next_cursor is not None
        total_known = len(normalized)
    else:
        page = normalized
        if truncated is None:
            truncated = False
        if total_known is None:
            total_known = len(page)

    return GraphRegionsResponse(
        run_id=run_id,
        event_count=event_count,
        regions=[GraphRegionResponse(**region) for region in page],
        truncated=truncated,
        total_known=total_known,
        next_cursor=next_cursor,
        partial=partial,
        collection_meta=dict(collection_meta or {}),
    )


def present_graph_topology_from_events(
    run_id: str,
    events: list[EventEnvelope],
) -> GraphTopologyResponse:
    """Offline replay adapter for callers that still provide full events."""
    if not events:
        return present_graph_topology(run_id, (), event_count=0)
    topology = project_graph_topology(events)
    entries: list[TopologyEntry] = []
    entries.extend(
        (cast(TopologyKind, "node"), cast(Mapping[str, Any], node)) for node in topology["nodes"]
    )
    entries.extend(
        (cast(TopologyKind, "edge"), cast(Mapping[str, Any], edge)) for edge in topology["edges"]
    )
    return present_graph_topology(
        run_id,
        entries,
        event_count=max(event.position for event in events),
    )


def present_graph_topology_from_projection(
    run_id: str,
    projection: GraphProjection,
    *,
    event_count: int,
    cursor: int = 0,
    limit: int = 100,
) -> GraphTopologyResponse:
    """Normalize a complete projection into the bounded topology presenter."""
    topology = project_graph_topology([], projection=projection)
    entries: list[TopologyEntry] = []
    entries.extend(
        (cast(TopologyKind, "node"), cast(Mapping[str, Any], node)) for node in topology["nodes"]
    )
    entries.extend(
        (cast(TopologyKind, "edge"), cast(Mapping[str, Any], edge)) for edge in topology["edges"]
    )
    return present_graph_topology(
        run_id,
        entries,
        event_count=event_count,
        cursor=cursor,
        limit=limit,
    )


def present_graph_topology_from_view(
    run_id: str,
    view: Mapping[str, Any],
    *,
    event_count: int,
    cursor: int = 0,
    limit: int = 100,
) -> GraphTopologyResponse:
    """Normalize a stored topology view into the bounded presenter."""
    nodes = [
        cast(Mapping[str, Any], item) for item in view.get("nodes", ()) if isinstance(item, Mapping)
    ]
    edges = [
        cast(Mapping[str, Any], item) for item in view.get("edges", ()) if isinstance(item, Mapping)
    ]
    entries: list[TopologyEntry] = []
    entries.extend((cast(TopologyKind, "node"), item) for item in nodes)
    entries.extend((cast(TopologyKind, "edge"), item) for item in edges)
    return present_graph_topology(
        run_id,
        entries,
        event_count=event_count,
        cursor=cursor,
        limit=limit,
    )


def _region_entries_from_projection(projection: GraphProjection) -> list[dict[str, Any]]:
    task_states = project_task_states([], projection=projection)
    blockers = project_final_invariant_blockers([], projection=projection)
    blockers_by_region: dict[str, list[FinalInvariantBlockerResponse]] = {}
    snapshot_authority = task_region_snapshot_authority_view(projection)
    for blocker in blockers:
        task_region_id = blocker.get("task_region_id")
        if isinstance(task_region_id, str) and task_region_id:
            blockers_by_region.setdefault(task_region_id, []).append(
                FinalInvariantBlockerResponse(**cast(dict[str, Any], blocker))
            )
    region_ids = sorted(set(task_states) | set(blockers_by_region))
    return [
        {
            "task_region_id": region_id,
            "state": task_states.get(region_id, "blocked"),
            "blockers": blockers_by_region.get(region_id, []),
            **region_snapshot_representation(snapshot_authority.get(region_id)),
        }
        for region_id in region_ids
    ]


def present_graph_regions_from_events(
    run_id: str,
    events: list[EventEnvelope],
) -> GraphRegionsResponse:
    """Offline replay adapter for callers that still provide full events."""
    if not events:
        return present_graph_regions(run_id, (), event_count=0)
    return present_graph_regions(
        run_id,
        _region_entries_from_projection(build_projection(events)),
        event_count=max(event.position for event in events),
    )


def present_graph_regions_from_projection(
    run_id: str,
    projection: GraphProjection,
    *,
    event_count: int,
    cursor: int = 0,
    limit: int = 100,
) -> GraphRegionsResponse:
    """Normalize a complete projection into the bounded region presenter."""
    return present_graph_regions(
        run_id,
        _region_entries_from_projection(projection),
        event_count=event_count,
        cursor=cursor,
        limit=limit,
    )


def present_graph_regions_from_view(
    run_id: str,
    view: Mapping[str, Any],
    *,
    event_count: int,
    cursor: int = 0,
    limit: int = 100,
) -> GraphRegionsResponse:
    """Normalize a stored region view into the bounded presenter."""
    regions = [
        cast(Mapping[str, Any], item)
        for item in view.get("regions", ())
        if isinstance(item, Mapping)
    ]
    return present_graph_regions(
        run_id,
        regions,
        event_count=event_count,
        cursor=cursor,
        limit=limit,
    )


def _read_page_metadata(value: Any) -> GraphReadPageMetadataResponse | None:
    if not isinstance(value, dict):
        return None
    raw = cast(dict[str, Any], value)
    total_known = raw.get("total_known")
    cursor = raw.get("next_cursor")
    raw_fields = raw.get("fields")
    fields = {
        name: item
        for name, field_value in (
            cast(dict[str, Any], raw_fields).items() if isinstance(raw_fields, dict) else ()
        )
        if (item := _read_page_metadata(field_value)) is not None
    }
    field_cursor = _route_metadata_cursor(fields)
    owner = raw.get("owner")
    original_bytes = raw.get("original_bytes")
    digest = raw.get("sha256")
    return GraphReadPageMetadataResponse(
        owner=owner if isinstance(owner, str) else None,
        truncated=raw.get("truncated") is True,
        total_known=total_known if isinstance(total_known, int) else 0,
        next_cursor=(
            field_cursor
            if field_cursor is not None
            else cursor
            if isinstance(cursor, (str, int))
            else None
        ),
        original_bytes=original_bytes if isinstance(original_bytes, int) else None,
        sha256=digest if isinstance(digest, str) else None,
        fields=fields,
    )


def _route_metadata_cursor(
    metadata: dict[str, GraphReadPageMetadataResponse],
) -> str | int | None:
    cursors = [
        (path, item.next_cursor)
        for path, item in sorted(metadata.items())
        if item.truncated and item.next_cursor is not None
    ]
    if not cursors:
        return None
    unique = {cursor for _, cursor in cursors}
    if len(unique) == 1:
        return cursors[0][1]
    encoded = json.dumps(cursors, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"aggregate:sha256:{sha256(encoded.encode()).hexdigest()}"


def read_page_metadata(value: Any) -> GraphReadPageMetadataResponse | None:
    """Normalize one persisted bounded-collection metadata value."""
    return _read_page_metadata(value)


def route_metadata_cursor(
    metadata: dict[str, GraphReadPageMetadataResponse],
) -> str | int | None:
    """Route one cursor across bounded collection metadata."""
    return _route_metadata_cursor(metadata)


def snapshot_page_metadata(
    snapshot: Any,
    fields: tuple[str, ...],
) -> tuple[dict[str, GraphReadPageMetadataResponse], dict[str, Any]]:
    """Normalize persisted bounded-collection metadata for API presenters."""
    raw_decisions: Any = snapshot.decisions
    decisions = cast(dict[str, Any], raw_decisions) if isinstance(raw_decisions, dict) else {}
    raw_contract = decisions.get(_GRAPH_READ_CONTRACT_KEY)
    typed_contract = cast(dict[str, Any], raw_contract) if isinstance(raw_contract, dict) else {}
    candidate_collections = typed_contract.get("collections", {})
    raw_collections = (
        cast(dict[str, Any], candidate_collections)
        if isinstance(candidate_collections, dict)
        else {}
    )
    metadata: dict[str, GraphReadPageMetadataResponse] = {}
    for name in fields:
        item = _read_page_metadata(raw_collections.get(name))
        if item is not None:
            metadata[name] = item
    truncated = any(item.truncated for item in metadata.values())
    next_cursor = _route_metadata_cursor(metadata)
    return metadata, {
        "truncated": truncated,
        "total_known": max((item.total_known for item in metadata.values()), default=0),
        "next_cursor": next_cursor,
    }


def _scheduler_response(
    run_id: str,
    scheduler_view: Mapping[str, Any],
    lease_view: Mapping[str, Any],
    *,
    event_count: int,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
    page_meta: Mapping[str, Any] | None = None,
) -> SchedulerViewResponse:
    return SchedulerViewResponse(
        run_id=run_id,
        event_count=event_count,
        scheduler=SchedulerViewResponseBody(
            ready=cast(list[str], scheduler_view.get("ready", [])),
            blocked=[
                SchedulerBlockedNodeResponse(**entry)
                for entry in cast(list[dict[str, Any]], scheduler_view.get("blocked", []))
            ],
            waiting_resources=[
                SchedulerBlockedNodeResponse(**entry)
                for entry in cast(list[dict[str, Any]], scheduler_view.get("waiting_resources", []))
            ],
            waiting_gates=[
                SchedulerBlockedNodeResponse(**entry)
                for entry in cast(list[dict[str, Any]], scheduler_view.get("waiting_gates", []))
            ],
        ),
        leases=LeaseViewResponse(
            active=[
                LeaseViewEntryResponse(**entry)
                for entry in cast(list[dict[str, Any]], lease_view.get("active", []))
            ],
            suspended=[
                LeaseViewEntryResponse(**entry)
                for entry in cast(list[dict[str, Any]], lease_view.get("suspended", []))
            ],
        ),
        collection_meta=dict(collection_meta or {}),
        **dict(page_meta or {}),
    )


def present_graph_scheduler(
    run_id: str,
    scheduler_view: Mapping[str, Any],
    lease_view: Mapping[str, Any],
    *,
    event_count: int,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
    page_meta: Mapping[str, Any] | None = None,
) -> SchedulerViewResponse:
    """Present normalized scheduler and lease facts without reading storage."""
    return _scheduler_response(
        run_id,
        scheduler_view,
        lease_view,
        event_count=event_count,
        collection_meta=collection_meta,
        page_meta=page_meta,
    )


def present_graph_scheduler_from_events(
    run_id: str,
    events: list[EventEnvelope],
) -> SchedulerViewResponse:
    """Offline replay adapter that normalizes event facts into the presenter."""
    if not events:
        return present_graph_scheduler(run_id, {}, {}, event_count=0)
    projection = build_projection(events)
    return present_graph_scheduler(
        run_id,
        project_scheduler_view(events, projection=projection),
        project_lease_view(events, projection=projection),
        event_count=max(event.position for event in events),
    )


def present_graph_scheduler_from_snapshot(
    run_id: str,
    snapshot: Any | None,
) -> SchedulerViewResponse:
    """Normalize a complete bounded scheduler snapshot into the presenter."""
    if snapshot is None:
        return present_graph_scheduler(run_id, {}, {}, event_count=0)
    scheduler_view = cast(dict[str, Any], snapshot.scheduler)
    lease_view = cast(dict[str, Any], snapshot.lease_view)
    collection_meta, page_meta = snapshot_page_metadata(snapshot, ("scheduler", "lease_view"))
    return present_graph_scheduler(
        run_id,
        scheduler_view,
        lease_view,
        event_count=int(snapshot.position),
        collection_meta=collection_meta,
        page_meta=page_meta,
    )


def _decision_response(
    run_id: str,
    view: Mapping[str, Any],
    *,
    event_count: int,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
    page_meta: Mapping[str, Any] | None = None,
) -> DecisionViewResponse:
    return DecisionViewResponse(
        run_id=run_id,
        event_count=event_count,
        graph_position=event_count,
        pending_gates=[
            PendingGateDecisionResponse(**entry)
            for entry in cast(list[dict[str, Any]], view.get("pending_gates", []))
        ],
        appeals=[
            AppealDecisionResponse(**entry)
            for entry in cast(list[dict[str, Any]], view.get("appeals", []))
        ],
        review=ReviewReadinessResponse(
            **cast(dict[str, Any], view.get("review", {"ready": False, "blockers": []}))
        ),
        collection_meta=dict(collection_meta or {}),
        **dict(page_meta or {}),
    )


def present_graph_decisions(
    run_id: str,
    view: Mapping[str, Any],
    *,
    event_count: int,
    collection_meta: Mapping[str, GraphReadPageMetadataResponse] | None = None,
    page_meta: Mapping[str, Any] | None = None,
) -> DecisionViewResponse:
    """Present normalized decision facts without reading storage."""
    return _decision_response(
        run_id,
        view,
        event_count=event_count,
        collection_meta=collection_meta,
        page_meta=page_meta,
    )


def present_graph_decisions_from_events(
    run_id: str,
    events: list[EventEnvelope],
) -> DecisionViewResponse:
    """Offline replay adapter that normalizes event facts into the presenter."""
    if not events:
        return present_graph_decisions(run_id, {}, event_count=0)
    return present_graph_decisions(
        run_id,
        project_decision_view(events),
        event_count=max(event.position for event in events),
    )


def present_graph_decisions_from_snapshot(
    run_id: str,
    snapshot: Any | None,
) -> DecisionViewResponse:
    """Normalize a complete bounded decisions snapshot into the presenter."""
    if snapshot is None:
        return present_graph_decisions(run_id, {}, event_count=0)
    view = cast(dict[str, Any], snapshot.decisions)
    collection_meta, page_meta = snapshot_page_metadata(snapshot, ("decisions",))
    return present_graph_decisions(
        run_id,
        view,
        event_count=int(snapshot.position),
        collection_meta=collection_meta,
        page_meta=page_meta,
    )
