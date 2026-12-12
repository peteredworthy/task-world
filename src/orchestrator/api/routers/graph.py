"""Graph projection API endpoints."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Any, Iterable, Literal, NoReturn, TypedDict, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import Path as ApiPath
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api.deps import (
    get_artifact_store_resolver,
    get_crash_barrier_status_reader,
    get_global_config,
    get_graph_store,
    get_graph_run_lifecycle_service,
    get_run_repository,
    get_session_factory,
    get_workflow_service,
)
from orchestrator.api.auth import InvalidTokenError, validate_token
from orchestrator.artifacts import (
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    ArtifactStoreResolver,
    StoredArtifactRef,
)
from orchestrator.api.presenters import (
    DEFAULT_GRAPH_PATCH_ATTEMPT_LIMIT,
    MAX_GRAPH_PATCH_ATTEMPT_LIMIT,
    GRAPH_HEALTH_MAX_DETAILS,
    build_expired_lease_rows as _build_expired_lease_rows,
    build_graph_health_response as _build_graph_health_response,
    build_graph_patch_attempts_response as _build_graph_patch_attempts_response,
    compact_node_detail_event_positions,
    present_graph_file_state_report,
    present_graph_health,
    present_graph_patch_attempts,
    present_graph_decisions_from_events,
    present_graph_decisions_from_snapshot,
    present_graph_regions,
    present_graph_scheduler_from_events,
    present_graph_scheduler_from_snapshot,
    present_graph_topology,
    present_graph_node_detail_from_summary,
)
from orchestrator.api.schemas.graph import (
    ArtifactHash,
    GraphEventResponse,
    GraphReadPageMetadataResponse,
    GraphProjectionResponse,
    GraphTopologyResponse,
    DecisionViewResponse,
    PendingGateDecisionResponse as _PendingGateDecisionResponse,
    ReviewReadinessResponse as _ReviewReadinessResponse,
    RecordGraphDecisionRequest,
    RecordGraphDecisionResponse,
    ResolveTaskUnitRequest,
    ResolveTaskUnitResponse,
    SchedulerViewResponse,
    SchedulerBlockedNodeResponse as _SchedulerBlockedNodeResponse,
    SchedulerViewResponseBody as _SchedulerViewResponseBody,
    GraphHealthResponse,
    GraphGateCleanupIssueResponse,
    GraphGateCleanupStatusResponse,
    GraphSemanticWorkspaceIssueResponse,
    GraphRuntimeHealthResponse,
    ResolveValidationEnvironmentBlockageRequest,
    ResolveValidationEnvironmentBlockageResponse,
    CrashBarrierStatusResponse,
    NodeDetailResponse,
    FileStateReportResponse,
    GraphPatchAttemptsResponse,
    SubmitGraphPatchRequest,
    SubmitGraphPatchResponse,
    FinalInvariantBlockerResponse,
    FinalInvariantBlockersResponse,
    GraphRegionsResponse,
)
from orchestrator.config import GlobalConfig
from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    GraphRuntimeSupervisionRepository,
    GraphSubmissionGateAuditRepository,
    RunRepository,
)
from orchestrator.graph import (
    program_result,
    TASK_REVISION_EXHAUSTED,
    Actor,
    ActorKind,
    EventEnvelope,
    GraphCommandContext,
    PatchCommandContext,
    build_projection,
    project_final_invariant_blockers,
    execution_attempts_view,
    leases_view,
    project_leases,
    project_node_states,
    project_ready_nodes,
    project_run_state,
    run_state as graph_run_state,
    project_task_states,
)
from orchestrator.graph_runtime import (
    CrashBarrier,
    GRAPH_READ_CONTRACTS,
    GraphController,
    GraphExpectedPositionMismatch,
    GraphExecutionTrace,
    read_graph_execution_trace,
    GraphReadModelUnavailable,
    GraphRunLifecycleService,
    StaleProjectionError,
    bounded_crash_barrier_readback,
    bound_graph_json,
)
from orchestrator.graph_runtime.store import (
    BoundedFullGraphEvent,
    GraphEventStore,
    GraphEventSummary,
    GraphNodeDetailSummary,
    GRAPH_FIXED_VIEW_ITEMS,
)
from orchestrator.state import RunNotFoundError
from orchestrator.workflow import (
    GraphRunnerRuntimeObserved,
    GraphSemanticWorkspaceObserved,
    InvalidTransitionError,
)

# Historical imports are part of the router compatibility surface used by
# read-contract callers, even though presentation now lives in presenters.
PendingGateDecisionResponse = _PendingGateDecisionResponse
ReviewReadinessResponse = _ReviewReadinessResponse
SchedulerBlockedNodeResponse = _SchedulerBlockedNodeResponse
SchedulerViewResponseBody = _SchedulerViewResponseBody
build_expired_lease_rows = _build_expired_lease_rows
build_graph_health_response = _build_graph_health_response
build_graph_patch_attempts_response = _build_graph_patch_attempts_response

router = APIRouter(prefix="/api/runs", tags=["graph"])

DEFAULT_GRAPH_EVENT_LIMIT = 50
MAX_GRAPH_EVENT_LIMIT = 100
GATE_CLEANUP_HISTORY_LIMIT = 256
SEMANTIC_WORKSPACE_ISSUE_LIMIT = 20
DEFAULT_FILE_STATE_PAGE_LIMIT = 20
MAX_FILE_STATE_PAGE_LIMIT = 100
DEFAULT_FILE_STATE_PATH_LIMIT = 50
MAX_FILE_STATE_PATH_LIMIT = 200
_GRAPH_READ_CONTRACT_KEY = "_graph_read_contract"
_ARCHIVAL_READ_CONTRACT_KEY = "_graph_archival_read_contract"
_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX = "outbox:"
_GRAPH_RESPONSE_BYTES = 262_144
_FINAL_BLOCKER_OUTBOX_STRING_BYTES = 512


class _ApiGraphClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class _ApiGraphIdGenerator:
    def next_id(self, prefix: str = "") -> str:
        return f"{prefix}-{uuid4().hex}"


def _raise_read_model_unavailable(error: GraphReadModelUnavailable) -> NoReturn:
    raise HTTPException(
        status_code=503,
        detail={
            "code": "read_model_unavailable",
            "run_id": error.run_id,
            "read_model": error.owner_read_model_name,
            "current_position": error.current_position,
            "reason": error.reason,
            "retryable": True,
        },
    ) from error


def _raise_expected_position_mismatch(error: GraphExpectedPositionMismatch) -> NoReturn:
    """Tell a multi-view client to abandon its obsolete graph anchor."""
    raise HTTPException(
        status_code=409,
        detail={
            "code": "expected_position_mismatch",
            "run_id": error.run_id,
            "expected_position": error.expected_position,
            "current_position": error.current_position,
            "retryable": True,
        },
    ) from error


class _BoundedPayloadMetadata(TypedDict):
    truncated: bool
    original_bytes: int | None
    sha256: str | None


def _unpack_archival_items(
    items: Iterable[dict[str, Any]],
    *,
    identity_fields: tuple[str, ...],
) -> tuple[list[dict[str, Any]], bool, dict[str, GraphReadPageMetadataResponse]]:
    """Remove storage-only archival metadata and expose it truthfully at the API boundary."""
    unpacked: list[dict[str, Any]] = []
    partial = False
    metadata: dict[str, GraphReadPageMetadataResponse] = {}
    for index, raw_item in enumerate(items, start=1):
        item = dict(raw_item)
        raw_contract = item.pop(_ARCHIVAL_READ_CONTRACT_KEY, None)
        identity = next(
            (
                item[field]
                for field in identity_fields
                if isinstance(item.get(field), str) and item[field]
            ),
            f"entry-{index}",
        )
        if isinstance(raw_contract, dict):
            typed_contract = cast(dict[str, object], raw_contract)
        else:
            typed_contract = None
        if typed_contract is not None and typed_contract.get("partial") is True:
            partial = True
            raw_fields = typed_contract.get("fields")
            if isinstance(raw_fields, dict):
                prefix = str(identity)
                for path, value in cast(dict[str, object], raw_fields).items():
                    if isinstance(value, dict):
                        metadata[f"{prefix}:{path}"] = GraphReadPageMetadataResponse(
                            **cast(dict[str, Any], value)
                        )
        unpacked.append(item)
    return unpacked, partial, metadata


def _event_to_response(
    event: EventEnvelope,
    *,
    payload_mode: Literal["full", "summary"] = "full",
) -> GraphEventResponse:
    payload, metadata = _bounded_rendered_payload(
        graph_event_payload(event, payload_mode=payload_mode),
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


def _bounded_full_event_to_response(event: BoundedFullGraphEvent) -> GraphEventResponse:
    """Render a selected full-event row without ever decoding an oversized body."""
    if event.payload_json is None:
        return GraphEventResponse(
            event_id=event.event_id,
            event_type=event.event_type,
            run_id=event.run_id,
            position=event.position,
            timestamp=event.timestamp,
            payload={},
            payload_truncated=True,
            payload_original_bytes=event.payload_original_bytes,
            payload_sha256=None,
        )
    payload = json.loads(event.payload_json)
    if not isinstance(payload, dict):
        # Stored graph envelopes always have object payloads.  Do not turn a
        # malformed legacy row into an unbounded/error-prone request decode.
        return GraphEventResponse(
            event_id=event.event_id,
            event_type=event.event_type,
            run_id=event.run_id,
            position=event.position,
            timestamp=event.timestamp,
            payload={},
            payload_truncated=True,
            payload_original_bytes=event.payload_original_bytes,
            payload_sha256=None,
        )
    bounded, metadata = _bounded_rendered_payload(
        cast(dict[str, Any], payload), contract_key="events_full"
    )
    return GraphEventResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        run_id=event.run_id,
        position=event.position,
        timestamp=event.timestamp,
        payload=bounded,
        payload_truncated=metadata["truncated"],
        payload_original_bytes=metadata["original_bytes"],
        payload_sha256=metadata["sha256"],
    )


def _summary_to_response(event: GraphEventSummary) -> GraphEventResponse:
    stored_metadata = event.payload.get(_GRAPH_READ_CONTRACT_KEY)
    canonical_payload = {
        key: value for key, value in event.payload.items() if key != _GRAPH_READ_CONTRACT_KEY
    }
    metadata = _BoundedPayloadMetadata(
        truncated=False,
        original_bytes=None,
        sha256=None,
    )
    if isinstance(stored_metadata, dict):
        typed_stored = cast(dict[str, Any], stored_metadata)
        if typed_stored.get("truncated") is True:
            original_bytes = typed_stored.get("original_bytes")
            digest = typed_stored.get("sha256")
            metadata = _BoundedPayloadMetadata(
                truncated=True,
                original_bytes=original_bytes if isinstance(original_bytes, int) else None,
                sha256=digest if isinstance(digest, str) else None,
            )
    return GraphEventResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        run_id=event.run_id,
        position=event.position,
        timestamp=event.timestamp,
        payload=canonical_payload,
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
        original_bytes = result["original_bytes"]
        digest = result["sha256"]
        return bounded, {
            "truncated": result["truncated"] is True,
            "original_bytes": original_bytes if isinstance(original_bytes, int) else None,
            "sha256": digest if isinstance(digest, str) else None,
        }
    original = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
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
    return (
        {key: bounded[key] for key in identity_keys if key in bounded},
        {
            "truncated": True,
            "original_bytes": len(original),
            "sha256": sha256(original).hexdigest(),
        },
    )


def graph_event_payload(
    event: EventEnvelope,
    *,
    payload_mode: Literal["full", "summary"],
) -> dict[str, Any]:
    payload = dict(event.payload)
    if event.event_type == "command_rejected" or event.event_type.startswith("callback_rejected_"):
        payload.setdefault("disposition", "rejected")
    if payload_mode == "full":
        return payload
    return _summary_payload(payload)


def _summary_payload(payload: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "accepted_patches",
        "actor_role",
        "allowed_actions",
        "authority",
        "blocker",
        "blockers",
        "command_type",
        "disposition",
        "command_definition",
        "execution_id",
        "generation",
        "grade",
        "graph_verifier_grades",
        "kind",
        "lease_generation",
        "lease_id",
        "new_state",
        "node_id",
        "node_kind",
        "outcome",
        "patch_id",
        "patch_ops",
        "patch_rejection_reasons",
        "port",
        "producer_node_id",
        "preconditions",
        "proposed_by_node_id",
        "reason",
        "record_id",
        "record_kind",
        "rejected_patches",
        "rejection_reason",
        "resource_claims",
        "role",
        "state",
        "task_region_id",
        "to_state",
        "tokens",
        "tokens_by_node",
        "tokens_by_node_kind",
    }
    summarized = {key: value for key, value in payload.items() if key in keys}
    ops = payload.get("ops") or payload.get("operations")
    if isinstance(ops, list):
        summarized["patch_ops"] = len(cast(list[Any], ops))
    value = payload.get("value")
    if isinstance(value, dict):
        typed_value = cast(dict[str, Any], value)
        grades = typed_value.get("grades")
        if grades is not None:
            value_summary: dict[str, Any] = {"grades": grades}
            outcome = typed_value.get("outcome")
            if isinstance(outcome, str):
                value_summary["outcome"] = outcome
            summarized["value"] = value_summary
    grades = payload.get("grades")
    if grades is not None:
        summarized["grades"] = grades
    return summarized


def build_graph_projection_response(
    run_id: str,
    events: list[EventEnvelope],
) -> GraphProjectionResponse:
    if not events:
        return GraphProjectionResponse(
            run_id=run_id,
            event_count=0,
            run_state=None,
            node_states={},
            task_states={},
            leases={},
            ready_nodes=[],
        )

    # Fold once and reuse across every view below, instead of each project_*
    # call re-folding the full event stream from scratch.
    projection = build_projection(events)
    return GraphProjectionResponse(
        run_id=run_id,
        event_count=max(event.position for event in events),
        run_state=project_run_state(events, projection=projection),
        node_states=project_node_states(events, projection=projection),
        task_states=project_task_states(events, projection=projection),
        leases=project_leases(events, projection=projection),
        ready_nodes=project_ready_nodes(events, projection=projection),
    )


def build_graph_projection_response_from_snapshot(
    run_id: str,
    snapshot: Any | None,
) -> GraphProjectionResponse:
    if snapshot is None:
        return GraphProjectionResponse(
            run_id=run_id,
            event_count=0,
            run_state=None,
            node_states={},
            task_states={},
            leases={},
            ready_nodes=[],
        )
    collection_meta, page_meta = _snapshot_page_metadata(
        snapshot,
        ("node_states", "task_states", "leases", "ready_nodes"),
    )
    return GraphProjectionResponse(
        run_id=run_id,
        event_count=int(snapshot.position),
        run_state=cast(str | None, snapshot.run_state),
        node_states=cast(dict[str, str], snapshot.node_states),
        task_states=cast(dict[str, str], snapshot.task_states),
        leases=cast(dict[str, dict[str, Any]], snapshot.leases),
        ready_nodes=cast(list[str], snapshot.ready_nodes),
        collection_meta=collection_meta,
        **page_meta,
    )


def _snapshot_page_metadata(
    snapshot: Any,
    fields: tuple[str, ...],
) -> tuple[dict[str, GraphReadPageMetadataResponse], dict[str, Any]]:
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
        raw = raw_collections.get(name)
        item = _read_page_metadata(raw)
        if item is None:
            continue
        metadata[name] = item
    truncated = any(item.truncated for item in metadata.values())
    next_cursor = _route_metadata_cursor(metadata)
    return metadata, {
        "truncated": truncated,
        "total_known": max((item.total_known for item in metadata.values()), default=0),
        "next_cursor": next_cursor,
    }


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


def _contains_partial_graph_contract(value: Any) -> bool:
    """Detect truthful nested truncation already embedded by bounded owners."""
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


def build_final_invariant_blockers_response(
    run_id: str,
    events: list[EventEnvelope],
    *,
    failed_outbox_rows: list[GraphOutboxModel] | None = None,
) -> FinalInvariantBlockersResponse:
    return FinalInvariantBlockersResponse(
        run_id=run_id,
        event_count=max((event.position for event in events), default=0),
        blockers=[
            FinalInvariantBlockerResponse(**cast(dict[str, Any], blocker))
            for blocker in project_final_invariant_blockers(events)
        ]
        + _failed_outbox_blocker_responses(run_id, failed_outbox_rows or [])[0],
    )


def build_final_invariant_blockers_response_from_projection(
    run_id: str,
    projection: Any,
    *,
    event_count: int,
    failed_outbox_rows: list[GraphOutboxModel] | None = None,
    cursor: int = 0,
    limit: int = GRAPH_FIXED_VIEW_ITEMS,
) -> FinalInvariantBlockersResponse:
    """Render a bounded final-blocker page from the current checkpoint.

    Passing an empty event list selects the projection-native variants of
    history-derived facts.  The checkpoint is the durable, incrementally
    advanced read owner; GET must not replay ``events_v2``.
    """
    blockers = [
        FinalInvariantBlockerResponse(**cast(dict[str, Any], blocker))
        for blocker in project_final_invariant_blockers([], projection=projection)
    ] + _failed_outbox_blocker_responses(run_id, failed_outbox_rows or [])[0]
    page = blockers[cursor : cursor + limit]
    next_cursor = cursor + len(page) if cursor + len(page) < len(blockers) else None
    return FinalInvariantBlockersResponse(
        run_id=run_id,
        event_count=event_count,
        blockers=page,
        truncated=next_cursor is not None,
        total_known=len(blockers),
        next_cursor=next_cursor,
    )


def build_final_invariant_blockers_response_from_view(
    run_id: str,
    view: dict[str, Any],
    *,
    event_count: int,
    failed_outbox_rows: list[GraphOutboxModel],
    cursor: int,
    limit: int,
) -> FinalInvariantBlockersResponse:
    blockers = [
        FinalInvariantBlockerResponse(**cast(dict[str, Any], blocker))
        for blocker in view.get("blockers", [])
        if isinstance(blocker, dict)
    ] + _failed_outbox_blocker_responses(run_id, failed_outbox_rows)[0]
    page = blockers[cursor : cursor + limit]
    next_cursor = cursor + len(page) if cursor + len(page) < len(blockers) else None
    return FinalInvariantBlockersResponse(
        run_id=run_id,
        event_count=event_count,
        blockers=page,
        truncated=next_cursor is not None,
        total_known=len(blockers),
        next_cursor=next_cursor,
    )


@dataclass(frozen=True)
class _FailedOutboxRow:
    """The non-payload columns needed by the failed-outbox overlay."""

    outbox_id: int
    event_id: str
    kind: str
    last_error: str | None
    attempts: int


def _bounded_outbox_text(
    value: str,
    *,
    field: str,
    metadata: dict[str, GraphReadPageMetadataResponse],
    identity: str,
) -> str:
    """Keep an outbox overlay typed while reporting an omitted string exactly.

    Outbox ``payload`` is deliberately never selected by this route.  These
    text columns are independently bounded before becoming part of a public
    final-blocker response, so a failed side effect cannot bypass the archival
    page contract.
    """
    encoded = value.encode()
    if len(encoded) <= _FINAL_BLOCKER_OUTBOX_STRING_BYTES:
        return value
    digest = sha256(encoded).hexdigest()
    metadata[f"{identity}:$.{field}"] = GraphReadPageMetadataResponse(
        owner="final_blockers",
        truncated=True,
        total_known=1,
        next_cursor=f"sha256:{digest}",
        original_bytes=len(encoded),
        sha256=digest,
    )
    return f"sha256:{digest}"


def _failed_outbox_blocker_responses(
    run_id: str,
    rows: Iterable[_FailedOutboxRow | GraphOutboxModel],
) -> tuple[list[FinalInvariantBlockerResponse], bool, dict[str, GraphReadPageMetadataResponse]]:
    """Build bounded failed-outbox overlays without decoding their JSON payloads."""
    blockers: list[FinalInvariantBlockerResponse] = []
    metadata: dict[str, GraphReadPageMetadataResponse] = {}
    for row in rows:
        identity = f"outbox:{row.outbox_id}"
        event_id = _bounded_outbox_text(
            row.event_id, field="support_ids[0]", metadata=metadata, identity=identity
        )
        kind = _bounded_outbox_text(
            row.kind, field="outbox_kind", metadata=metadata, identity=identity
        )
        error = _bounded_outbox_text(
            row.last_error or "unknown error",
            field="outbox_last_error",
            metadata=metadata,
            identity=identity,
        )
        blockers.append(
            FinalInvariantBlockerResponse(
                kind="failed_outbox_row",
                reason=f"outbox row failed for run {run_id}: {kind}: {error}",
                state="failed",
                support_ids=[event_id],
                run_id=run_id,
                outbox_id=row.outbox_id,
                outbox_event_id=event_id,
                outbox_kind=kind,
                outbox_last_error=error,
                outbox_attempts=row.attempts,
            )
        )
    return blockers, bool(metadata), metadata


def _pack_failed_outbox_overlay(
    blockers: list[FinalInvariantBlockerResponse],
    metadata: dict[str, GraphReadPageMetadataResponse],
    *,
    byte_budget: int,
) -> tuple[list[FinalInvariantBlockerResponse], dict[str, GraphReadPageMetadataResponse]]:
    """Select a fitting overlay prefix before it joins an archival page.

    The response model adds a small amount of JSON framing around each
    blocker.  Reserve that framing here rather than assuming the archival
    owner's budget covers a separate, live outbox namespace.
    """
    packed: list[FinalInvariantBlockerResponse] = []
    used = 0
    for blocker in blockers:
        item_bytes = (
            len(json.dumps(blocker.model_dump(mode="json"), separators=(",", ":")).encode()) + 64
        )
        if packed and used + item_bytes > byte_budget:
            break
        if not packed and item_bytes > byte_budget:
            break
        packed.append(blocker)
        used += item_bytes
    kept_ids = {
        f"outbox:{blocker.outbox_id}:" for blocker in packed if blocker.outbox_id is not None
    }
    return packed, {
        key: value
        for key, value in metadata.items()
        if any(key.startswith(prefix) for prefix in kept_ids)
    }


build_scheduler_view_response = present_graph_scheduler_from_events
build_scheduler_view_response_from_snapshot = present_graph_scheduler_from_snapshot
build_decision_view_response = present_graph_decisions_from_events
build_decision_view_response_from_snapshot = present_graph_decisions_from_snapshot


@router.get("/{run_id}/graph/executions/{execution_id}/trace")
async def get_execution_trace(
    run_id: str,
    execution_id: Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_.:-]{1,256}$")],
    unit_id: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_.:-]{1,512}$")] = None,
    revision: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    sessions: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    repo: RunRepository = Depends(get_run_repository),
) -> GraphExecutionTrace:
    """Trace one exact execution without exposing protected prompt or tool payloads."""
    await repo.get(run_id)
    async with sessions() as session:
        trace = await read_graph_execution_trace(
            session, run_id, execution_id, unit_id=unit_id, revision=revision
        )
    if trace is None:
        raise HTTPException(status_code=404, detail="Execution evidence not found")
    return trace


@router.get("/{run_id}/artifacts/{sha256_hex}")
async def get_run_artifact(
    run_id: str,
    sha256_hex: ArtifactHash,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=65_536, ge=1, le=1_048_576),
    graph_store: GraphEventStore = Depends(get_graph_store),
    repo: RunRepository = Depends(get_run_repository),
    artifact_stores: ArtifactStoreResolver = Depends(get_artifact_store_resolver),
) -> Response:
    """Return an authorized byte range only after complete-blob verification."""
    run = await repo.get(run_id)
    content_hash = f"sha256:{sha256_hex}"
    raw_ref = await graph_store.read_authorized_artifact_reference(run_id, content_hash)
    if raw_ref is None:
        raise HTTPException(status_code=404, detail="Artifact reference not found for run")
    try:
        ref = StoredArtifactRef.model_validate(raw_ref)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Artifact reference is malformed") from exc
    try:
        content, total = await (await artifact_stores.for_run(run)).read_range(
            ref, offset=offset, limit=limit
        )
    except ArtifactNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artifact blob not found") from exc
    except ArtifactIntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="Artifact blob failed integrity verification",
        ) from exc
    if offset >= total:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{total}"},
        )
    end = offset + len(content)
    return Response(
        content=content,
        status_code=206,
        media_type=ref.media_type,
        headers={"Content-Range": f"bytes {offset}-{max(offset, end) - 1}/{total}"},
    )


@router.get("/{run_id}/graph", response_model=GraphProjectionResponse)
async def get_graph_projection(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> GraphProjectionResponse:
    try:
        snapshot = await graph_store.read_current_projection_snapshot(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    return build_graph_projection_response_from_snapshot(run_id, snapshot)


@router.get("/{run_id}/graph/result")
async def get_program_result(
    run_id: str, graph_store: GraphEventStore = Depends(get_graph_store)
) -> dict[str, Any]:
    """Read the exact terminal fact from a current, durable projection."""
    try:
        checkpoint = await graph_store.read_current_projection_view(run_id)
        if checkpoint is None:
            raise HTTPException(status_code=409, detail="Awaiting program seed")
        return program_result(checkpoint.projection)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/{run_id}/graph/health", response_model=GraphHealthResponse)
async def get_graph_health(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    service: Any = Depends(get_workflow_service),
) -> GraphHealthResponse:
    """Return bounded graph diagnostics only for a persisted run."""
    try:
        await service.get_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc
    health = await graph_store.read_bounded_graph_health(
        run_id, detail_limit=GRAPH_HEALTH_MAX_DETAILS
    )
    return present_graph_health(run_id, health)


@router.get("/{run_id}/graph/crash-barrier", response_model=CrashBarrierStatusResponse)
async def get_graph_crash_barrier_status(
    run_id: str,
    service: Any = Depends(get_workflow_service),
    barrier: CrashBarrier = Depends(get_crash_barrier_status_reader),
) -> CrashBarrierStatusResponse:
    """Read exact-run crash-drill state directly from its durable file boundary."""
    try:
        await service.get_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc
    state = barrier.read_status()
    if state is None:
        return CrashBarrierStatusResponse(run_id=run_id, enabled=False, state=None)
    readback = bounded_crash_barrier_readback(state)
    if readback.get("run_id") != run_id:
        return CrashBarrierStatusResponse(run_id=run_id, enabled=False, state=None)
    return CrashBarrierStatusResponse(run_id=run_id, enabled=True, state=readback)


async def _read_gate_cleanup_status(
    session: AsyncSession,
    run_id: str,
    active_execution_owners: dict[str, str | None],
    active_semantic_owners: set[tuple[str, str, str, int]],
    paused: bool,
) -> GraphGateCleanupStatusResponse:
    cleanup_issue_payload: dict[str, Any] | None = None
    cleanup_issue_status: Literal["complete", "partial"] = "complete"
    # The aggregate index bounds the work, including for runs without an
    # active lease: a semantic workspace can outlive its finalized attempt.
    tail = list(
        await session.execute(
            select(EventV2Model.event_type, EventV2Model.payload)
            .where(EventV2Model.aggregate_id == run_id)
            .order_by(EventV2Model.position.desc())
            .limit(GATE_CLEANUP_HISTORY_LIMIT + 1)
        )
    )
    seen_executions: set[str] = set()
    semantic_seen: dict[str, tuple[str, str, str, int, str, str]] = {}
    semantic_issues: list[GraphSemanticWorkspaceIssueResponse] = []
    semantic_status: Literal["complete", "partial"] = (
        "partial" if len(tail) > GATE_CLEANUP_HISTORY_LIMIT else "complete"
    )
    for event_type, raw_payload in tail[:GATE_CLEANUP_HISTORY_LIMIT]:
        if event_type == "graph_semantic_workspace_observed":
            try:
                workspace = GraphSemanticWorkspaceObserved.model_validate_json(raw_payload)
            except ValidationError:
                semantic_status = "partial"
                continue
            if workspace.run_id != run_id:
                semantic_status = "partial"
                continue
            identity = (
                workspace.node_id,
                workspace.execution_id,
                workspace.lease_id,
                workspace.lease_generation,
                workspace.workspace_root,
                workspace.checkout,
            )
            previous_identity = semantic_seen.get(workspace.ownership_id)
            if previous_identity is not None:
                if previous_identity != identity:
                    semantic_status = "partial"
                continue
            semantic_seen[workspace.ownership_id] = identity
            owner = (
                workspace.node_id,
                workspace.execution_id,
                workspace.lease_id,
                workspace.lease_generation,
            )
            if workspace.state == "workspace_settled" or (
                owner in active_semantic_owners
                and not paused
                and not workspace.operator_attention_required
            ):
                continue
            if len(semantic_issues) >= SEMANTIC_WORKSPACE_ISSUE_LIMIT:
                semantic_status = "partial"
                continue
            semantic_issues.append(
                GraphSemanticWorkspaceIssueResponse(
                    node_id=workspace.node_id,
                    execution_id=workspace.execution_id,
                    lease_id=workspace.lease_id,
                    lease_generation=workspace.lease_generation,
                    ownership_id=workspace.ownership_id,
                    state=workspace.state,
                    workspace_root=workspace.workspace_root,
                    checkout=workspace.checkout,
                    reason=workspace.reason
                    or "Agent workspace ownership or cleanup has not been confirmed.",
                )
            )
            continue
        if event_type != "graph_submission_gate_audited" or not active_execution_owners:
            continue
        candidate = json.loads(raw_payload)
        execution_id = candidate.get("execution_id")
        if (
            candidate.get("phase") != "gate_ownership"
            or not isinstance(execution_id, str)
            or execution_id not in active_execution_owners
            or execution_id in seen_executions
            or active_execution_owners.get(execution_id) != candidate.get("node_id")
        ):
            continue
        seen_executions.add(execution_id)
        status = candidate.get("status")
        report = candidate.get("report")
        attention = (
            isinstance(report, dict)
            and cast(dict[str, Any], report).get("operator_attention_required") is True
        )
        if cleanup_issue_payload is None and (
            status == "cleanup_denied"
            or (status in {"workspace_preparing", "workspace_cleanup"} and (paused or attention))
        ):
            cleanup_issue_payload = candidate
    if len(tail) > GATE_CLEANUP_HISTORY_LIMIT and len(seen_executions) < len(
        active_execution_owners
    ):
        cleanup_issue_status = "partial"
    cleanup_issue: GraphGateCleanupIssueResponse | None = None
    if cleanup_issue_payload is not None:
        report = cleanup_issue_payload.get("report")
        if isinstance(report, dict):
            report = cast(dict[str, Any], report)
            phase = report.get("phase")
            issue_state = cast(
                Literal["cleanup_denied", "workspace_preparing", "workspace_cleanup"],
                cleanup_issue_payload["status"],
            )
            raw_reason = report.get("reason")
            raw_group_id = report.get("process_group_id")
            raw_checkout = report.get("checkout")
            if issue_state == "workspace_preparing":
                reason = (
                    "Temporary workspace preparation did not finish safely; "
                    "Git or hook processes may still be running."
                )
            elif issue_state == "workspace_cleanup":
                reason = (
                    "Temporary workspace cleanup did not finish safely; "
                    "Git or hook processes may still be running."
                )
            else:
                reason = (
                    raw_reason[:1_000]
                    if isinstance(raw_reason, str) and raw_reason
                    else "Permission to stop the validation process was denied."
                )
            cleanup_issue = GraphGateCleanupIssueResponse(
                node_id=cleanup_issue_payload["node_id"],
                execution_id=cleanup_issue_payload["execution_id"],
                phase=phase if phase in {"baseline", "submission"} else None,
                state=issue_state,
                reason=reason,
                process_group_id=(
                    raw_group_id
                    if issue_state == "cleanup_denied"
                    and isinstance(raw_group_id, int)
                    and not isinstance(raw_group_id, bool)
                    and raw_group_id > 0
                    else None
                ),
                checkout=raw_checkout[:4_096] if isinstance(raw_checkout, str) else None,
            )
    return GraphGateCleanupStatusResponse(
        gate_cleanup_issue=cleanup_issue,
        gate_cleanup_issue_status=cleanup_issue_status,
        semantic_workspace_issues=semantic_issues,
        semantic_workspace_issue_status=semantic_status,
    )


@router.get("/{run_id}/graph/gate-cleanup", response_model=GraphGateCleanupStatusResponse)
async def get_graph_gate_cleanup(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    service: Any = Depends(get_workflow_service),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> GraphGateCleanupStatusResponse:
    """Read current gate attention with a bounded canonical event tail."""
    try:
        await service.get_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc
    try:
        checkpoint = await graph_store.read_current_projection_view(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    leases = leases_view(checkpoint.projection) if checkpoint is not None else {}
    active_execution_owners = {
        lease.execution_id: lease.node_id
        for lease in leases.values()
        if lease.state in {"active", "suspended"} and lease.execution_id is not None
    }
    active_semantic_owners = {
        (lease.node_id, lease.execution_id, lease.lease_id, lease.generation)
        for lease in leases.values()
        if lease.state == "active"
        and lease.node_id is not None
        and lease.execution_id is not None
        and lease.generation is not None
    }
    paused = checkpoint is not None and graph_run_state(checkpoint.projection) in {
        "pausing",
        "paused",
        "stopping",
    }
    async with session_factory() as session:
        return await _read_gate_cleanup_status(
            session, run_id, active_execution_owners, active_semantic_owners, paused
        )


@router.get("/{run_id}/graph/runtime-health", response_model=GraphRuntimeHealthResponse)
async def get_graph_runtime_health(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    service: Any = Depends(get_workflow_service),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    gate_cursor: int = Query(default=0, ge=0),
    gate_limit: int = Query(default=10, ge=1, le=20),
) -> GraphRuntimeHealthResponse:
    """Return DB-backed driver facts plus authoritative staged/witness state."""
    try:
        await service.get_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc
    try:
        checkpoint = await graph_store.read_current_projection_view(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    attempts = execution_attempts_view(checkpoint.projection) if checkpoint is not None else {}
    leases = leases_view(checkpoint.projection) if checkpoint is not None else {}
    attempt_rows = [
        {
            "execution_id": execution_id,
            "node_id": attempt.node_id,
            "state": attempt.state,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "completion_disposition": attempt.completion_disposition,
            "recovery_reason": attempt.recovery_reason,
            "recovery_error_detail": attempt.recovery_error_detail,
            "recovery_first_error_detail": attempt.recovery_first_error_detail,
            "recovery_id": attempt.recovery_id,
            "recovery_max_attempts": attempt.recovery_max_attempts,
            "retry_after_recovery": attempt.retry_after_recovery,
            "retry_scheduled": attempt.retry_scheduled,
            "recovery_scope": attempt.recovery_scope,
            "continuation_resolution_id": attempt.continuation_resolution_id,
            "continuation_resolution_status": attempt.continuation_resolution_status,
            "continuation_snapshot_selection": attempt.continuation_snapshot_selection,
            "continuation_snapshot_id": attempt.continuation_snapshot_id,
            "rejected_candidate": (
                {
                    "snapshot_id": attempt.recovery_snapshot_id,
                    "snapshot_ref": attempt.recovery_snapshot_ref,
                    "commit_sha": attempt.recovery_commit_sha,
                    "tree_sha": attempt.final_tree_sha,
                    "boundary_hash": attempt.final_boundary_hash,
                }
                if attempt.recovery_snapshot_id is not None
                and attempt.recovery_reason
                in {
                    "submission_format_rejected",
                    "candidate_check_failed",
                    "validation_environment_blocked",
                }
                else None
            ),
        }
        for execution_id, attempt in sorted(attempts.items())
    ]
    disposition_counts: dict[str, int] = {}
    for attempt in attempts.values():
        if attempt.completion_disposition is not None:
            disposition_counts[attempt.completion_disposition] = (
                disposition_counts.get(attempt.completion_disposition, 0) + 1
            )
    async with session_factory() as session:
        supervision = await GraphRuntimeSupervisionRepository(session).get(run_id)
        audits = await GraphSubmissionGateAuditRepository(session).list_for_run(
            run_id, after_id=gate_cursor, limit=gate_limit
        )
        runtime_event_rows = list(
            await session.scalars(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
                .order_by(EventV2Model.position.desc())
                .limit(21)
            )
        )
        active_execution_owners = {
            lease.execution_id: lease.node_id
            for lease in leases.values()
            if lease.state in {"active", "suspended"} and lease.execution_id is not None
        }
        active_semantic_owners = {
            (lease.node_id, lease.execution_id, lease.lease_id, lease.generation)
            for lease in leases.values()
            if lease.state == "active"
            and lease.node_id is not None
            and lease.execution_id is not None
            and lease.generation is not None
        }
        cleanup_status = await _read_gate_cleanup_status(
            session,
            run_id,
            active_execution_owners,
            active_semantic_owners,
            checkpoint is not None
            and graph_run_state(checkpoint.projection) in {"pausing", "paused", "stopping"},
        )
    audit_rows: list[dict[str, Any]] = []
    for audit in audits:
        raw_commands: object = audit.report.get("results") or audit.report.get("commands") or []
        commands = (
            cast(list[dict[str, Any]], raw_commands) if isinstance(raw_commands, list) else []
        )
        bounded_commands = [
            {
                key: command.get(key)
                for key in (
                    "command",
                    "command_sha256",
                    "source",
                    "status",
                    "exit_code",
                    "duration_ms",
                    "stdout_sha256",
                    "stderr_sha256",
                    "stdout_bytes",
                    "stderr_bytes",
                    "stdout_truncated",
                    "stderr_truncated",
                    "failure_category",
                    "failed_test_ids",
                    "failure_identity_status",
                )
            }
            for command in commands[:8]
        ]
        audit_rows.append(
            {
                "id": audit.id,
                "phase": audit.phase,
                "node_id": audit.node_id,
                "execution_id": audit.execution_id,
                "base_snapshot_id": audit.base_snapshot_id,
                "base_tree_sha": audit.base_tree_sha,
                "candidate_tree_sha": audit.candidate_tree_sha,
                "status": audit.status,
                "failure_fingerprint": audit.failure_fingerprint,
                "durable_audit_reference": f"graph-event:{run_id}:{audit.id}",
                "created_at": audit.created_at.isoformat(),
                "commands": bounded_commands,
            }
        )
    active_leases = sum(lease.state == "active" for lease in leases.values())
    suspended_leases = sum(lease.state == "suspended" for lease in leases.values())
    runtime_rows: list[dict[str, Any]] = []
    for event_row in runtime_event_rows[:20]:
        observation = GraphRunnerRuntimeObserved.model_validate(json.loads(event_row.payload))
        payload = observation.model_dump(mode="json")
        runtime_rows.append(
            {
                key: payload.get(key)
                for key in (
                    "timestamp",
                    "node_id",
                    "execution_id",
                    "lease_id",
                    "lease_generation",
                    "runner_type",
                    "state",
                    "pid",
                    "process_create_time",
                    "command_sha256",
                    "reason",
                    "root_error",
                )
            }
        )
    return GraphRuntimeHealthResponse(
        run_id=run_id,
        graph_position=checkpoint.position if checkpoint is not None else 0,
        driver=(
            {
                "observed_position": supervision.observed_position,
                "last_progress_at": supervision.last_progress_at.isoformat(),
                "last_reconciled_at": supervision.last_reconciled_at.isoformat(),
                "no_progress_attempts": supervision.no_progress_attempts,
                "generation": supervision.driver_generation,
                "state": supervision.driver_state,
                "last_action": supervision.last_action,
                "stalled_execution_id": supervision.stalled_execution_id,
                "stall_deadline_at": (
                    supervision.stall_deadline_at.isoformat()
                    if supervision.stall_deadline_at is not None
                    else None
                ),
                "expired_lease_count": supervision.expired_lease_count,
                "root_error": supervision.root_error,
            }
            if supervision is not None
            else None
        ),
        attempt_counts={
            "total": len(attempts),
            "staged": sum(value.state == "submission_staged" for value in attempts.values()),
            "witnessed": sum(value.state == "completion_witnessed" for value in attempts.values()),
            "finalized": sum(value.state == "finalized" for value in attempts.values()),
        },
        attempts=attempt_rows[:20],
        attempts_truncated=len(attempt_rows) > 20,
        lease_counts={
            "total": len(leases),
            "active": active_leases,
            "suspended": suspended_leases,
            "expired": sum(lease.state == "expired" for lease in leases.values()),
            "released": sum(lease.state == "released" for lease in leases.values()),
            "revoked": sum(lease.state == "revoked" for lease in leases.values()),
        },
        runner_runtime=runtime_rows,
        runner_runtime_truncated=len(runtime_event_rows) > 20,
        dispositions=disposition_counts,
        gate_audits=audit_rows,
        next_gate_audit_cursor=(audits[-1].id if len(audits) == gate_limit else None),
        gate_cleanup_issue=cleanup_status.gate_cleanup_issue,
        gate_cleanup_issue_status=cleanup_status.gate_cleanup_issue_status,
        semantic_workspace_issues=cleanup_status.semantic_workspace_issues,
        semantic_workspace_issue_status=cleanup_status.semantic_workspace_issue_status,
    )


@router.post(
    "/{run_id}/graph/runtime-health/resolve-validation-environment-blockage",
    response_model=ResolveValidationEnvironmentBlockageResponse,
)
async def resolve_validation_environment_blockage(
    run_id: str,
    request: ResolveValidationEnvironmentBlockageRequest,
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> ResolveValidationEnvironmentBlockageResponse:
    """Request identity-checked operator continuation from one retained snapshot."""
    current_position = await graph_store.current_position(run_id)
    if current_position == 0:
        raise HTTPException(status_code=404, detail="Graph not found for run")
    controller = GraphController(
        session_factory,
        _ApiGraphClock(),
        _ApiGraphIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=config.journal.max_bytes,
    )
    try:
        result = await controller.handle_command(
            run_id,
            current_position,
            "resolve_validation_environment_blockage",
            request.model_dump(mode="json"),
            context=GraphCommandContext(
                run_id=run_id,
                current_graph_position=current_position,
                actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            ),
        )
    except StaleProjectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    rejection = next(
        (event for event in result.events if event.event_type == "command_rejected"), None
    )
    if rejection is not None:
        raise HTTPException(status_code=409, detail=str(rejection.payload.get("reason")))
    requested = next(
        (
            event
            for event in result.events
            if event.event_type == "validation_environment_blockage_resolution_requested"
        ),
        None,
    )
    if requested is None:
        raise HTTPException(status_code=409, detail="blockage resolution was already requested")
    return ResolveValidationEnvironmentBlockageResponse(
        run_id=run_id,
        graph_position=result.projection_position,
        resolution_id=str(requested.payload["resolution_id"]),
        status="restoration_pending",
    )


@router.get("/{run_id}/graph/topology", response_model=GraphTopologyResponse, deprecated=True)
async def get_graph_topology(
    run_id: str,
    response: Response,
    graph_store: GraphEventStore = Depends(get_graph_store),
    cursor: int = Query(default=0, ge=0),
    limit: int = Query(default=GRAPH_FIXED_VIEW_ITEMS, ge=1, le=GRAPH_FIXED_VIEW_ITEMS),
    expected_position: int | None = Query(default=None, ge=0),
) -> GraphTopologyResponse:
    response.headers["Deprecation"] = "true"
    try:
        archival = await graph_store.read_current_archival_view_page(
            run_id,
            "topology",
            after_sequence=cursor,
            limit=limit,
            expected_position=expected_position,
        )
    except GraphExpectedPositionMismatch as error:
        _raise_expected_position_mismatch(error)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    if archival is None:
        return present_graph_topology(run_id, (), event_count=0)
    position, page = archival
    items, partial, collection_meta = _unpack_archival_items(
        page.items,
        identity_fields=("node_id", "edge_id"),
    )
    entries: list[tuple[Literal["node", "edge"], dict[str, Any]]] = [
        (cast(Literal["node", "edge"], item.pop("_entry_kind")), item)
        for item in items
        if item.get("_entry_kind") in {"node", "edge"}
    ]
    return present_graph_topology(
        run_id=run_id,
        event_count=position,
        entries=entries,
        truncated=page.truncated,
        total_known=page.total_known,
        next_cursor=page.next_cursor,
        partial=partial,
        collection_meta=collection_meta,
    )


@router.get("/{run_id}/graph/patches", response_model=GraphPatchAttemptsResponse)
async def get_graph_patch_attempts(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    from_position: int = Query(default=0, ge=0),
    limit: int = Query(
        default=DEFAULT_GRAPH_PATCH_ATTEMPT_LIMIT,
        ge=1,
        le=MAX_GRAPH_PATCH_ATTEMPT_LIMIT,
    ),
) -> GraphPatchAttemptsResponse:
    page = await graph_store.read_graph_patch_attempt_page(
        run_id,
        after_position=from_position,
        limit=limit,
    )
    current_graph_position = await graph_store.current_position(run_id)
    return present_graph_patch_attempts(
        run_id,
        page,
        current_graph_position=current_graph_position,
        limit=limit,
    )


@router.post(
    "/{run_id}/graph/patch",
    response_model=SubmitGraphPatchResponse,
    response_model_exclude_none=True,
)
async def submit_operator_graph_patch(
    run_id: str,
    request: SubmitGraphPatchRequest,
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> SubmitGraphPatchResponse:
    current_position = await graph_store.current_position(run_id)
    if current_position == 0:
        raise HTTPException(status_code=404, detail="Graph not found for run")

    patch_id = request.patch_id or f"operator-patch-{uuid4().hex}"
    payload = request.model_dump(exclude_none=True)
    payload.update(
        {
            "patch_id": patch_id,
            "base_graph_position": request.base_graph_position
            if request.base_graph_position is not None
            else current_position,
        }
    )
    controller = GraphController(
        session_factory,
        _ApiGraphClock(),
        _ApiGraphIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=config.journal.max_bytes,
    )
    try:
        result = await controller.handle_command(
            run_id,
            current_position,
            "submit_patch",
            payload,
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=current_position,
                actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
                actor_role="human",
                proposed_by_node_id="human-operator",
            ),
        )
    except GraphReadModelUnavailable as exc:
        # Patch validation reads the bounded runtime checkpoint before it can
        # decide whether a submitted base is current.  A missing/stale owner
        # must remain a retryable read-model failure, never an accidental 500.
        _raise_read_model_unavailable(exc)
    except StaleProjectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    rejection = next(
        (
            event
            for event in result.events
            if event.event_type in {"graph_patch_rejected", "command_rejected"}
        ),
        None,
    )
    if rejection is not None:
        reason = rejection.payload.get("reason", "graph patch rejected")
        raise HTTPException(status_code=409, detail=str(reason))

    return SubmitGraphPatchResponse(
        run_id=run_id,
        graph_position=result.projection_position,
        accepted=True,
        patch_id=patch_id,
        events=[_event_to_response(event) for event in result.events],
    )


@router.get("/{run_id}/graph/final-blockers", response_model=FinalInvariantBlockersResponse)
async def get_graph_final_blockers(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    cursor: str = Query(default="0"),
    limit: int = Query(default=GRAPH_FIXED_VIEW_ITEMS, ge=1, le=GRAPH_FIXED_VIEW_ITEMS),
    expected_position: int | None = Query(default=None, ge=0),
) -> FinalInvariantBlockersResponse:
    cursor_kind, cursor_value = _parse_final_blocker_cursor(cursor)
    try:
        archival = await graph_store.read_current_archival_view_page(
            run_id,
            "final_blockers",
            after_sequence=cursor_value if cursor_kind == "archival" else 0,
            # The outbox continuation only needs the checkpoint/total facts;
            # do not fetch a page that belongs to the previous namespace.
            limit=limit if cursor_kind == "archival" else 1,
            expected_position=expected_position,
        )
    except GraphExpectedPositionMismatch as error:
        _raise_expected_position_mismatch(error)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    archived_total = archival[1].total_known if archival is not None else 0
    archival_items = archival[1].items if archival is not None and cursor_kind == "archival" else ()
    archival_has_more = bool(
        archival is not None and cursor_kind == "archival" and archival[1].truncated
    )
    # Failed-outbox rows are a second cursor namespace.  Overlay them only
    # after the archival namespace is exhausted; otherwise every archival page
    # would repeat the same outbox prefix before its cursor can advance.
    remaining = 0 if archival_has_more else max(0, limit - len(archival_items))
    async with session_factory() as session:
        failed_count = int(
            await session.scalar(
                select(func.count())
                .select_from(GraphOutboxModel)
                .where(GraphOutboxModel.run_id == run_id)
                .where(GraphOutboxModel.status == "failed")
            )
            or 0
        )
        # Do not select ``payload`` here.  It is opaque side-effect input and
        # may be much larger than the public diagnostic overlay; selecting the
        # explicit scalar columns keeps this read outside the JSON decode path.
        failed_query = (
            select(
                GraphOutboxModel.outbox_id,
                GraphOutboxModel.event_id,
                GraphOutboxModel.kind,
                GraphOutboxModel.last_error,
                GraphOutboxModel.attempts,
            )
            .where(GraphOutboxModel.run_id == run_id)
            .where(GraphOutboxModel.status == "failed")
        )
        if cursor_kind == "outbox":
            failed_query = failed_query.where(GraphOutboxModel.outbox_id > cursor_value)
        result = await session.execute(
            failed_query.order_by(GraphOutboxModel.outbox_id).limit(remaining)
        )
        failed_outbox_rows = [
            _FailedOutboxRow(
                outbox_id=int(row.outbox_id),
                event_id=str(row.event_id),
                kind=str(row.kind),
                last_error=str(row.last_error) if row.last_error is not None else None,
                attempts=int(row.attempts),
            )
            for row in result
        ]
    failed, failed_partial, failed_meta = _failed_outbox_blocker_responses(
        run_id, failed_outbox_rows
    )

    if cursor_kind == "outbox":
        failed, failed_meta = _pack_failed_outbox_overlay(
            failed, failed_meta, byte_budget=_GRAPH_RESPONSE_BYTES - 4_096
        )
        failed_partial = bool(failed_meta)
        # A page can be exactly full even when there is no subsequent row.
        # Probe only the keyset successor, never a skipped offset range.
        next_cursor = (
            await _next_failed_outbox_cursor(
                session_factory, run_id, cast(int, failed[-1].outbox_id)
            )
            if failed_outbox_rows and failed
            else None
        )
        return FinalInvariantBlockersResponse(
            run_id=run_id,
            event_count=archival[0] if archival is not None else 0,
            blockers=failed,
            truncated=next_cursor is not None,
            total_known=archived_total + failed_count,
            next_cursor=next_cursor,
            partial=failed_partial,
            collection_meta=failed_meta,
        )

    if archival is None:
        failed, failed_meta = _pack_failed_outbox_overlay(
            failed, failed_meta, byte_budget=_GRAPH_RESPONSE_BYTES - 4_096
        )
        failed_partial = bool(failed_meta)
        next_cursor = (
            await _next_failed_outbox_cursor(
                session_factory,
                run_id,
                cast(int, failed[-1].outbox_id) if failed else 0,
            )
            if failed_outbox_rows
            else (f"{_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX}0" if failed_count else None)
        )
        return FinalInvariantBlockersResponse(
            run_id=run_id,
            event_count=0,
            blockers=failed,
            truncated=next_cursor is not None,
            total_known=failed_count,
            next_cursor=next_cursor,
            partial=failed_partial,
            collection_meta=failed_meta,
        )

    position, page = archival
    archival_payloads, archival_partial, archival_meta = _unpack_archival_items(
        archival_items,
        identity_fields=("node_id", "edge_id", "task_region_id", "proposal_id", "requirement_id"),
    )
    blockers = [FinalInvariantBlockerResponse(**item) for item in archival_payloads]
    archival_bytes = sum(
        len(json.dumps(blocker.model_dump(mode="json"), separators=(",", ":")).encode()) + 64
        for blocker in blockers
    )
    failed, failed_meta = _pack_failed_outbox_overlay(
        failed,
        failed_meta,
        byte_budget=max(0, _GRAPH_RESPONSE_BYTES - 4_096 - archival_bytes),
    )
    failed_partial = bool(failed_meta)
    blockers.extend(failed)
    total_known = archived_total + failed_count
    if page.truncated:
        next_cursor: str | int | None = page.next_cursor
    elif failed_outbox_rows:
        next_cursor = (
            await _next_failed_outbox_cursor(
                session_factory, run_id, cast(int, failed[-1].outbox_id)
            )
            if failed
            else f"{_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX}0"
        )
    else:
        next_cursor = f"{_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX}0" if failed_count else None
    return FinalInvariantBlockersResponse(
        run_id=run_id,
        event_count=position,
        blockers=blockers,
        truncated=next_cursor is not None,
        total_known=total_known,
        next_cursor=next_cursor,
        partial=archival_partial or failed_partial,
        collection_meta={**archival_meta, **failed_meta},
    )


def _parse_final_blocker_cursor(cursor: str) -> tuple[Literal["archival", "outbox"], int]:
    """Parse the two keyset cursor namespaces used by final blockers."""
    if cursor.isdecimal():
        return "archival", int(cursor)
    if cursor.startswith(_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX):
        raw_id = cursor.removeprefix(_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX)
        if raw_id.isdecimal():
            return "outbox", int(raw_id)
    raise HTTPException(
        status_code=422, detail="cursor must be a non-negative sequence or outbox:<id>"
    )


async def _next_failed_outbox_cursor(
    session_factory: async_sessionmaker[AsyncSession], run_id: str, after_outbox_id: int
) -> str | None:
    """Return the last consumed key only when a keyset successor exists."""
    async with session_factory() as session:
        next_id = await session.scalar(
            select(GraphOutboxModel.outbox_id)
            .where(GraphOutboxModel.run_id == run_id)
            .where(GraphOutboxModel.status == "failed")
            .where(GraphOutboxModel.outbox_id > after_outbox_id)
            .order_by(GraphOutboxModel.outbox_id)
            .limit(1)
        )
    return (
        f"{_FINAL_BLOCKER_OUTBOX_CURSOR_PREFIX}{after_outbox_id}" if next_id is not None else None
    )


@router.get("/{run_id}/graph/regions", response_model=GraphRegionsResponse, deprecated=True)
async def get_graph_regions(
    run_id: str,
    response: Response,
    graph_store: GraphEventStore = Depends(get_graph_store),
    cursor: int = Query(default=0, ge=0),
    limit: int = Query(default=GRAPH_FIXED_VIEW_ITEMS, ge=1, le=GRAPH_FIXED_VIEW_ITEMS),
    expected_position: int | None = Query(default=None, ge=0),
) -> GraphRegionsResponse:
    response.headers["Deprecation"] = "true"
    try:
        archival = await graph_store.read_current_archival_view_page(
            run_id,
            "regions",
            after_sequence=cursor,
            limit=limit,
            expected_position=expected_position,
        )
    except GraphExpectedPositionMismatch as error:
        _raise_expected_position_mismatch(error)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    if archival is None:
        return present_graph_regions(run_id, (), event_count=0)
    position, page = archival
    region_payloads, partial, collection_meta = _unpack_archival_items(
        page.items,
        identity_fields=("task_region_id",),
    )
    return present_graph_regions(
        run_id=run_id,
        event_count=position,
        regions=region_payloads,
        truncated=page.truncated,
        total_known=page.total_known,
        next_cursor=page.next_cursor,
        partial=partial,
        collection_meta=collection_meta,
    )


@router.get(
    "/{run_id}/graph/events",
    response_model=list[GraphEventResponse],
    responses={
        200: {
            "headers": {
                "X-Has-More": {
                    "description": "Whether another page of matching events exists.",
                    "schema": {"type": "boolean"},
                },
                "X-Next-Position": {
                    "description": (
                        "Inclusive from_position for the next page, or null when this is the "
                        "final or an empty page."
                    ),
                    "schema": {"type": "string", "pattern": r"^(null|[0-9]+)$"},
                },
                "X-Truncated-By-Bytes": {
                    "description": "Whether the response byte ceiling ended this page.",
                    "schema": {"type": "boolean"},
                },
            }
        }
    },
)
async def get_graph_events(
    run_id: str,
    response: Response,
    from_position: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_GRAPH_EVENT_LIMIT, ge=1, le=MAX_GRAPH_EVENT_LIMIT),
    payload_mode: Literal["summary", "full"] = Query(default="summary"),
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> list[GraphEventResponse]:
    if payload_mode == "summary":
        try:
            page = await graph_store.read_current_run_summary_page(
                run_id,
                from_position=from_position,
                limit=limit + 1,
            )
        except GraphReadModelUnavailable as error:
            _raise_read_model_unavailable(error)
        events = [_summary_to_response(event) for event in page[:limit]]
    else:
        page = await graph_store.read_bounded_full_event_page(
            run_id,
            from_position=from_position,
            limit=limit + 1,
            payload_byte_cap=GRAPH_READ_CONTRACTS["events_full"].budget.rendered_payload_byte_cap
            or GRAPH_READ_CONTRACTS["events_full"].byte_cap,
        )
        events = [_bounded_full_event_to_response(event) for event in page[:limit]]

    events, byte_truncated = _bounded_graph_event_page(events)
    has_more = len(page) > limit or byte_truncated
    response.headers["X-Has-More"] = str(has_more).lower()
    response.headers["X-Truncated-By-Bytes"] = str(byte_truncated).lower()
    response.headers["X-Next-Position"] = (
        str(events[-1].position + 1) if has_more and events else "null"
    )
    return events


def _bounded_graph_event_page(
    events: list[GraphEventResponse],
) -> tuple[list[GraphEventResponse], bool]:
    retained: list[GraphEventResponse] = []
    serialized_bytes = 2
    for event in events:
        encoded = json.dumps(
            event.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        separator_bytes = 1 if retained else 0
        if (
            serialized_bytes + separator_bytes + len(encoded)
            > GRAPH_READ_CONTRACTS["events_summary"].byte_cap
        ):
            return retained, True
        retained.append(event)
        serialized_bytes += separator_bytes + len(encoded)
    return retained, False


@router.get("/{run_id}/graph/scheduler", response_model=SchedulerViewResponse)
async def get_graph_scheduler_view(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> SchedulerViewResponse:
    try:
        snapshot = await graph_store.read_current_projection_snapshot(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    return present_graph_scheduler_from_snapshot(run_id, snapshot)


async def _include_live_decisions(
    run_id: str, response: DecisionViewResponse, graph_service: GraphRunLifecycleService
) -> DecisionViewResponse:
    actions = await graph_service.read_actionable_actions(run_id)
    if actions is None:
        return response
    present = {gate.node_id for gate in response.pending_gates}
    extra = [
        PendingGateDecisionResponse.model_validate(
            {
                **cast(dict[str, Any], action.get("details") or {}),
                "node_id": action["node_id"],
                "prompt": action.get("approval_prompt"),
            }
        )
        for action in actions
        if action.get("action_type") == "approval" and action.get("node_id") not in present
    ]
    if extra:
        all_gates = sorted([*response.pending_gates, *extra], key=lambda gate: gate.node_id)
        return response.model_copy(
            update={
                "pending_gates": all_gates[:100],
                "truncated": response.truncated or len(all_gates) > 100,
            }
        )
    return response


@router.get(
    "/{run_id}/graph/decisions",
    response_model=DecisionViewResponse,
    response_model_exclude_none=True,
)
async def get_graph_decision_view(
    run_id: str,
    graph_store: GraphEventStore = Depends(get_graph_store),
    graph_service: GraphRunLifecycleService = Depends(get_graph_run_lifecycle_service),
) -> DecisionViewResponse:
    try:
        snapshot = await graph_store.read_current_projection_snapshot(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    return await _include_live_decisions(
        run_id, present_graph_decisions_from_snapshot(run_id, snapshot), graph_service
    )


@router.post(
    "/{run_id}/graph/decisions",
    response_model=RecordGraphDecisionResponse,
    response_model_exclude_none=True,
)
async def record_graph_decision(
    run_id: str,
    request: RecordGraphDecisionRequest,
    http_request: Request,
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    graph_store: GraphEventStore = Depends(get_graph_store),
    graph_service: GraphRunLifecycleService = Depends(get_graph_run_lifecycle_service),
) -> RecordGraphDecisionResponse:
    operator = _request_operator(http_request)
    current_position = await graph_store.current_position(run_id)
    if current_position == 0:
        raise HTTPException(status_code=404, detail="Graph not found for run")
    if request.expected_graph_position != current_position:
        raise HTTPException(
            status_code=409,
            detail=(
                f"stale graph position: expected {request.expected_graph_position}, "
                f"current {current_position}"
            ),
        )

    controller = GraphController(
        session_factory,
        _ApiGraphClock(),
        _ApiGraphIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=config.journal.max_bytes,
    )
    try:
        command_payload = request.model_dump(
            exclude_none=True, exclude={"expected_graph_position", "decider"}
        )
        command_payload["decider"] = operator.model_dump(exclude_none=True)
        result = await controller.handle_command(
            run_id,
            request.expected_graph_position,
            "record_decision",
            command_payload,
            context=GraphCommandContext(
                run_id=run_id,
                current_graph_position=current_position,
                actor=operator,
            ),
        )
    except StaleProjectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    rejected = [event.payload for event in result.events if event.event_type == "command_rejected"]
    if rejected:
        reason = rejected[-1].get("reason", "decision rejected")
        raise HTTPException(status_code=409, detail=str(reason))

    response_events = list(result.events)
    # ``controller`` commits in its own session.  Read the compact owner in a
    # fresh session so this request's injected graph-store session cannot
    # return an identity-mapped pre-command snapshot.
    async with session_factory() as snapshot_session:
        try:
            post_decision_snapshot = await GraphEventStore(
                snapshot_session
            ).read_current_projection_snapshot(run_id)
        except GraphReadModelUnavailable as error:
            _raise_read_model_unavailable(error)
    if post_decision_snapshot is not None and post_decision_snapshot.run_state == "active":
        schedule_result = await controller.handle_command(
            run_id,
            result.projection_position,
            "schedule_tick",
            {
                "lease_seconds": 300,
                "max_grants": 0,
                "base_snapshot_id": "routine-snapshot",
            },
            context=GraphCommandContext(
                run_id=run_id,
                current_graph_position=result.projection_position,
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        response_events.extend(schedule_result.events)
    try:
        snapshot = await graph_store.read_current_projection_snapshot(run_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    return RecordGraphDecisionResponse(
        run_id=run_id,
        graph_position=snapshot.position if snapshot is not None else 0,
        events=[_event_to_response(event) for event in response_events],
        decision_view=await _include_live_decisions(
            run_id, present_graph_decisions_from_snapshot(run_id, snapshot), graph_service
        ),
    )


def _request_operator(http_request: Request) -> Actor:
    """Resolve the authenticated operator who issues a graph decision."""
    auth_config = http_request.app.state.auth_config
    if auth_config.auth_disabled:
        operator_id = "local-operator"
    else:
        authorization = http_request.headers.get("authorization", "")
        authorization_parts = authorization.split(" ", 1)
        token = authorization_parts[1] if len(authorization_parts) == 2 else ""
        try:
            claims = validate_token(auth_config, token)
        except InvalidTokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise HTTPException(status_code=401, detail="Authenticated operator has no subject")
        operator_id = subject
    return Actor(kind=ActorKind.HUMAN, id=operator_id, role="operator")


TaskUnitIdentifier = Annotated[
    str, ApiPath(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
]


@router.post(
    "/{run_id}/graph/units/{unit_id}/resolution",
    response_model=ResolveTaskUnitResponse,
)
async def resolve_graph_task_unit(
    run_id: str,
    unit_id: TaskUnitIdentifier,
    request: ResolveTaskUnitRequest,
    http_request: Request,
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    graph_store: GraphEventStore = Depends(get_graph_store),
    graph_service: GraphRunLifecycleService = Depends(get_graph_run_lifecycle_service),
) -> ResolveTaskUnitResponse:
    """Extend or accept a task unit that spent its revisions.

    When no other unit is still waiting, a run paused for this resolution is
    resumed so the next step can start.
    """
    operator = _request_operator(http_request)
    current_position = await graph_store.current_position(run_id)
    if current_position == 0:
        raise HTTPException(status_code=404, detail="Graph not found for run")
    command: dict[str, Any] = {
        "unit_id": unit_id,
        "action": request.action,
        "decider": operator.model_dump(exclude_none=True),
    }
    for field in ("expected_revision", "budget_extension", "guidance", "reason"):
        value = getattr(request, field)
        if value is not None:
            command[field] = value
    controller = GraphController(
        session_factory,
        _ApiGraphClock(),
        _ApiGraphIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=config.journal.max_bytes,
    )
    try:
        result = await controller.handle_command(
            run_id,
            current_position,
            "resolve_task_unit",
            command,
            context=GraphCommandContext(
                run_id=run_id, current_graph_position=current_position, actor=operator
            ),
        )
    except StaleProjectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    rejected = [event.payload for event in result.events if event.event_type == "command_rejected"]
    if rejected:
        raise HTTPException(
            status_code=409, detail=str(rejected[-1].get("reason", "resolution rejected"))
        )
    resumed = await _resume_after_unit_resolution(run_id, graph_service, session_factory)
    return ResolveTaskUnitResponse(
        run_id=run_id,
        unit_id=unit_id,
        action=request.action,
        graph_position=result.projection_position,
        resumed=resumed,
        events=[_event_to_response(event) for event in result.events],
    )


async def _resume_after_unit_resolution(
    run_id: str,
    graph_service: GraphRunLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    view = await graph_service.lifecycle_view(run_id)
    if view.status != "paused" or view.pause_reason != TASK_REVISION_EXHAUSTED:
        return False
    async with session_factory() as session:
        snapshot = await GraphEventStore(session).read_current_projection_snapshot(run_id)
    if snapshot is not None and snapshot.decisions.get("exhausted_units"):
        return False
    try:
        await graph_service.resume_run(run_id)
    except InvalidTransitionError:
        return False
    return True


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
    """Compatibility delegate for the API-owned bounded evidence presenter."""
    return present_graph_file_state_report(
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


def build_node_detail_response(
    run_id: str,
    node_id: str,
    events: list[EventEnvelope],
    *,
    payload_mode: Literal["full", "summary"] = "full",
) -> NodeDetailResponse | None:
    """Compatibility delegate for the API-owned bounded node presenter."""
    from orchestrator.api.presenters import present_graph_node_detail

    return present_graph_node_detail(run_id, node_id, events, payload_mode=payload_mode)


def build_node_detail_response_from_summary(
    summary: GraphNodeDetailSummary,
    *,
    full_events: list[EventEnvelope] | None = None,
) -> NodeDetailResponse:
    """Compatibility delegate for maintained-summary node presentation."""
    return present_graph_node_detail_from_summary(summary, full_events=full_events)


@router.get("/{run_id}/graph/file-state", response_model=FileStateReportResponse)
async def get_graph_file_state_report(
    run_id: str,
    from_position: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[
        int, Query(ge=1, le=MAX_FILE_STATE_PAGE_LIMIT)
    ] = DEFAULT_FILE_STATE_PAGE_LIMIT,
    path_limit: Annotated[
        int, Query(ge=1, le=MAX_FILE_STATE_PATH_LIMIT)
    ] = DEFAULT_FILE_STATE_PATH_LIMIT,
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> FileStateReportResponse:
    try:
        page = await graph_store.read_file_state_report_page(
            run_id,
            from_position=from_position,
            limit=limit,
            path_limit=path_limit,
        )
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    events = sorted((*page.boundaries, *page.associated_facts), key=lambda event: event.position)
    return present_graph_file_state_report(
        run_id,
        events,
        from_position=from_position,
        has_more=page.has_more,
        path_limit=path_limit,
        gatekeeper_fact_counts=page.associated_fact_counts,
        orphan_gatekeeper_fact_count=page.orphan_gatekeeper_fact_count,
        boundary_event_count=len(page.boundaries),
        next_position=(page.boundaries[-1].position + 1 if page.boundaries else None),
    )


@router.get("/{run_id}/graph/nodes/{node_id}", response_model=NodeDetailResponse)
async def get_graph_node_detail(
    run_id: str,
    node_id: str,
    payload_mode: Literal["summary", "full"] = Query(default="summary"),
    expected_position: int | None = Query(default=None, ge=0),
    graph_store: GraphEventStore = Depends(get_graph_store),
) -> NodeDetailResponse:
    current_position = await graph_store.current_position(run_id)
    if expected_position is not None and expected_position != current_position:
        _raise_expected_position_mismatch(
            GraphExpectedPositionMismatch(run_id, expected_position, current_position)
        )
    try:
        summary = await graph_store.read_current_node_detail_summary(run_id, node_id)
    except GraphReadModelUnavailable as error:
        _raise_read_model_unavailable(error)
    if summary is None:
        if await graph_store.current_position(run_id) == 0:
            raise HTTPException(status_code=404, detail="No graph projection found for run")
        raise HTTPException(status_code=404, detail="Graph node not found")
    if payload_mode == "full":
        try:
            full_events = await graph_store.read_run_positions(
                run_id,
                compact_node_detail_event_positions(summary.events),
            )
        except GraphReadModelUnavailable as error:
            _raise_read_model_unavailable(error)
        response = present_graph_node_detail_from_summary(summary, full_events=full_events)
    else:
        response = present_graph_node_detail_from_summary(summary)
    final_position = await graph_store.current_position(run_id)
    if final_position != current_position:
        _raise_expected_position_mismatch(
            GraphExpectedPositionMismatch(run_id, current_position, final_position)
        )
    return response.model_copy(update={"graph_position": current_position})
