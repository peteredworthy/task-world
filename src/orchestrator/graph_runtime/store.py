"""SQLite-backed event store for graph event envelopes."""

from __future__ import annotations

import json

from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime
from functools import cache
from hashlib import sha256
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Generic,
    Literal,
    Mapping,
    TypeVar,
    cast,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import (
    Integer,
    LargeBinary,
    Select,
    and_,
    bindparam,
    case,
    cast as sql_cast,
    delete,
    func,
    insert,
    or_,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    DecodedRowCache,
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    GraphEventSummaryModel,
    GraphFinalBlockerViewEntryModel,
    GraphNodeDetailCollectionFactModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
    GraphRegionViewEntryModel,
    GraphTopologyViewEntryModel,
    JsonlOutboxObserver,
    RunModel,
    StoredEvent,
    queue_event_outbox,
    resolve_default_journal_path_from_session,
)
from orchestrator.graph_runtime.run_budget import (
    GraphExecutionBudget,
    RepeatedRunFailure,
    RunEffortAccounting,
    read_budget_exhausted_reason,
)
from orchestrator.state import ModelTokenUsage
from orchestrator.graph import (
    node_states_view,
    ready_nodes_view,
    task_states_view,
    task_verification_authority_view,
    TaskVerificationAuthority,
    task_region_snapshot_authority_view,
    run_state as query_run_state,
    Actor,
    ActorKind,
    checkpoint_schema_is_current,
    EventEnvelope,
    MAX_EVENT_ENVELOPE_BYTES,
    EVENT_PAYLOAD_SPECS,
    GraphProjection,
    GRAPH_PROJECTION_PAYLOAD_FIELDS,
    LIGHT_GRAPH_PAYLOAD_FIELDS,
    NODE_DETAIL_PAYLOAD_FIELDS,
    PROJECTION_SCHEMA_VERSION,
    ProjectionCheckpointCodecError,
    ProjectionCheckpointEnvelope,
    ProjectionCheckpointIntegrityError,
    RetentionMode,
    SUMMARY_REBUILD_PAYLOAD_FIELDS,
    initial_projection,
    iter_archival_final_invariant_blockers,
    iter_archival_graph_topology_entries,
    project_decision_view,
    exhausted_unit_summaries_view,
    task_unit_progress_view,
    project_decision_view_from_projection,
    project_leases,
    project_lease_view,
    projection_from_checkpoint,
    projection_to_checkpoint,
    project_scheduler_view,
    reduce_event,
)
from orchestrator.graph_runtime.errors import GraphEventEnvelopeTooLargeError, StaleProjectionError

if TYPE_CHECKING:
    from orchestrator.graph_runtime.maintained_writers import MaintainedReadModelWriter

GRAPH_AGGREGATE_PREFIX = "graph:"
FILE_STATE_BOUNDARY_EVENT_TYPES = frozenset({"file_state_accepted", "file_state_rejected"})
FILE_STATE_GATEKEEPER_FACT_EVENT_TYPES = frozenset(
    {"gatekeeper_verdict_recorded", "gatekeeper_cost_recorded"}
)
MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY = 100
MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT = 100
MAX_EVIDENCE_DIGEST_EVENTS_PER_NODE = 20
MAX_EVIDENCE_DIGEST_LEASE_IDENTITIES_PER_NODE = 20
GRAPH_READ_CONTRACT_REVISION = 11
GRAPH_STRING_BYTES = 4_096
GRAPH_JSON_OBJECT_ENTRIES = 32
GRAPH_JSON_ARRAY_ITEMS = 50
GRAPH_JSON_DEPTH = 6
GRAPH_RESPONSE_BYTES = 262_144
GRAPH_FIXED_VIEW_ITEMS = 100
GRAPH_ARCHIVAL_ENTRY_BYTES = GRAPH_RESPONSE_BYTES // 4
# Keep room for route envelopes, Pydantic serialization differences, and the
# failed-outbox overlay on /final-blockers.  The page reader uses only this
# budget before it decodes persisted JSON.
GRAPH_ARCHIVAL_PAGE_PAYLOAD_BYTES = GRAPH_RESPONSE_BYTES - (4 * 1024)
# Compatibility alias retained for read-contract callers.  The value now caps
# the complete serialized EventEnvelope on both write and replay.
GRAPH_EVENT_PAYLOAD_BYTES = MAX_EVENT_ENVELOPE_BYTES
GRAPH_RUNTIME_TAIL_EVENTS = 128
GRAPH_READ_MODEL_REBUILD_BATCH_EVENTS = 100
READ_CONTRACT_KEY = "_graph_read_contract"
_READ_CONTRACT_KEY = READ_CONTRACT_KEY
ARCHIVAL_READ_CONTRACT_KEY = "_graph_archival_read_contract"
_ARCHIVAL_READ_CONTRACT_KEY = ARCHIVAL_READ_CONTRACT_KEY


HEAVY_GRAPH_EVENT_TYPES = frozenset(
    {
        "callback_accepted",
        "callback_rejected_conflict",
        "callback_rejected_stale",
        "file_state_accepted",
        "file_state_rejected",
        "output_record_accepted",
    }
)
_RUNNER_CACHE_CARRIER_EVENT_TYPES = frozenset(
    {
        "runner_baseline_recorded",
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runner_boundary_mismatch",
        "runner_recovery_requested",
        "runner_execution_finalized",
    }
)
_RUNNER_CACHE_CARRIER_PATHS = (
    "$.payload.cache_roots",
    "$.payload.observed_cache_roots",
    "$.payload.authorized_cache_roots",
    "$.payload.legacy_cache_root_paths",
)
SUMMARY_PAYLOAD_FIELDS = (
    "accepted_patches",
    "actor_role",
    "allowed_actions",
    "authority",
    "blocker",
    "command_binding",
    "command_definition",
    "command_type",
    "disposition",
    "candidate_id",
    "base_snapshot_selection",
    "base_snapshot_region_id",
    "base_snapshot_candidate_id",
    "execution_id",
    "evidence",
    "generation",
    "grade",
    "kind",
    "lease_generation",
    "lease_id",
    "manifest_hash",
    "new_state",
    "node",
    "node_id",
    "node_kind",
    "outcome",
    "patch_id",
    "port",
    "producer_node_id",
    "proposed_by_node_id",
    "reason",
    "record_id",
    "record_kind",
    "resource_claims",
    "preconditions",
    "rejected_patches",
    "rejection_reason",
    "role",
    "state",
    "task_region_id",
    "to_state",
    "tokens",
    "unit_id",
    "verifier_node_id",
)
SUMMARY_EDGE_FIELDS = frozenset(
    {"edge_id", "from_node_id", "to_node_id", "dependency_type", "patch_id"}
)
MAX_SUMMARY_EDGE_STRING_CHARS = 200
MAX_SUMMARY_CANDIDATE_ID_BYTES = 200
DECISION_RECORD_VALUE_FIELDS = (
    "decision",
    "decision_type",
    "decider",
    "scope",
    "consequence_summary",
    "default_option",
    "expires_at",
    "options",
    "reason",
    "requested_authority",
    "target_node_id",
    "target_region_id",
)
BOOLEAN_PAYLOAD_FIELDS = frozenset(
    {
        "active",
        "behavior_change",
        "deleted_snapshot_ref",
        "explicit_authority_required",
        "complete_node",
        "final_audit_required",
        "is_mutating",
        "new_behavior",
        "owns_file_state_snapshot",
        "paused",
        "rate_missing",
        "reliable_plan_one_horizon_authorized",
        "retry_after_recovery",
        "required",
        "requires_authority",
        "semantic_change",
        "validation_strengthening",
    }
)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class PydanticCollectionContract:
    """Serialization contract carried by a typed Pydantic collection field."""

    shape: Literal["list", "map"]
    max_items: int
    stable_identity: str
    ordering: Literal["lexical", "numeric"] = "lexical"
    continuation: bool = True
    byte_cap: int | None = None
    cursor_mode: Literal["retained", "next_integer"] = "retained"
    item_mode: Literal["typed", "opaque"] = "typed"


@dataclass(frozen=True, slots=True)
class PydanticOpaqueJson:
    """Marks JSON whose shape is intentionally not defined by the read schema."""

    continuation: bool = True
    root_object_entry_cap: int | None = None
    collapse_when_owner_exceeds: bool = True


def _list_contract(max_items: int, stable_identity: str) -> PydanticCollectionContract:
    return PydanticCollectionContract("list", max_items, stable_identity)


def _map_contract(max_items: int) -> PydanticCollectionContract:
    return PydanticCollectionContract("map", max_items, "key")


class _TypedReadModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class _SchedulerBlockedReadModel(_TypedReadModel):
    node_id: str
    reason: str


class _SchedulerReadModel(_TypedReadModel):
    ready: Annotated[list[str], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "self")]
    blocked: Annotated[
        list[_SchedulerBlockedReadModel],
        _list_contract(GRAPH_FIXED_VIEW_ITEMS, "node_id"),
    ]
    waiting_resources: Annotated[
        list[_SchedulerBlockedReadModel],
        _list_contract(GRAPH_FIXED_VIEW_ITEMS, "node_id"),
    ]
    waiting_gates: Annotated[
        list[_SchedulerBlockedReadModel],
        _list_contract(GRAPH_FIXED_VIEW_ITEMS, "node_id"),
    ]


class _LeaseReadModel(_TypedReadModel):
    lease_id: str
    node_id: str


class _LeaseViewReadModel(_TypedReadModel):
    active: Annotated[list[_LeaseReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "lease_id")]
    suspended: Annotated[list[_LeaseReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "lease_id")]


class _PendingGateReadModel(_TypedReadModel):
    node_id: str
    options: Annotated[list[str] | None, _list_contract(GRAPH_JSON_ARRAY_ITEMS, "self")] = None
    requested_authority: Annotated[
        list[str] | None, _list_contract(GRAPH_JSON_ARRAY_ITEMS, "self")
    ] = None


class _ExhaustedUnitReadModel(_TypedReadModel):
    unit_id: str
    findings: Annotated[list[str], _list_contract(GRAPH_JSON_ARRAY_ITEMS, "self")] = Field(
        default_factory=lambda: cast(list[str], [])
    )


class _TaskUnitAttemptReadModel(_TypedReadModel):
    attempt_num: int
    outcome: str


class _TaskUnitReadModel(_TypedReadModel):
    unit_id: str
    status: str
    phase: str
    revision: int
    revision_budget: int
    attempts: Annotated[
        list[_TaskUnitAttemptReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "attempt_num")
    ] = Field(default_factory=lambda: cast(list[_TaskUnitAttemptReadModel], []))


class _AppealReadModel(_TypedReadModel):
    node_id: str
    state: str
    outcome: str | None = None


class _ReviewReadModel(_TypedReadModel):
    ready: bool
    blockers: Annotated[list[str], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "self")]


class _DecisionReadModel(_TypedReadModel):
    task_verifications: Annotated[
        dict[str, TaskVerificationAuthority], _map_contract(GRAPH_FIXED_VIEW_ITEMS)
    ] = Field(default_factory=dict)
    pending_gates: Annotated[
        list[_PendingGateReadModel],
        _list_contract(GRAPH_FIXED_VIEW_ITEMS, "node_id"),
    ]
    appeals: Annotated[list[_AppealReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "node_id")]
    review: _ReviewReadModel
    exhausted_units: Annotated[
        list[_ExhaustedUnitReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "unit_id")
    ] = Field(default_factory=lambda: cast(list[_ExhaustedUnitReadModel], []))
    task_units: Annotated[
        list[_TaskUnitReadModel], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "unit_id")
    ] = Field(default_factory=lambda: cast(list[_TaskUnitReadModel], []))


class _NodeDetailRecordReadModel(_TypedReadModel):
    record_id: str
    value: Annotated[Any | None, PydanticOpaqueJson()] = None


class _ProjectionOwnerReadModel(_TypedReadModel):
    node_states: Annotated[dict[str, str], _map_contract(GRAPH_FIXED_VIEW_ITEMS)]
    task_states: Annotated[dict[str, str], _map_contract(GRAPH_FIXED_VIEW_ITEMS)]
    leases: Annotated[dict[str, dict[str, Any]], _map_contract(GRAPH_FIXED_VIEW_ITEMS)]
    ready_nodes: Annotated[list[str], _list_contract(GRAPH_FIXED_VIEW_ITEMS, "self")]
    scheduler: _SchedulerReadModel
    lease_view: _LeaseViewReadModel
    decisions: _DecisionReadModel


class _NodeDetailOwnerReadModel(_TypedReadModel):
    input_ports: Annotated[dict[str, list[str]], _map_contract(GRAPH_JSON_ARRAY_ITEMS)]
    output_records: Annotated[
        list[_NodeDetailRecordReadModel], _list_contract(GRAPH_JSON_ARRAY_ITEMS, "record_id")
    ]
    file_state_records: Annotated[
        list[_NodeDetailRecordReadModel], _list_contract(GRAPH_JSON_ARRAY_ITEMS, "record_id")
    ]
    leases: Annotated[list[dict[str, Any]], _list_contract(GRAPH_JSON_ARRAY_ITEMS, "lease_id")]
    active_lease: dict[str, Any] | None
    callback_history: Annotated[
        list[dict[str, Any]],
        PydanticCollectionContract(
            "list",
            GRAPH_JSON_ARRAY_ITEMS,
            "position",
            ordering="numeric",
            byte_cap=GRAPH_RESPONSE_BYTES // 6,
            cursor_mode="next_integer",
            item_mode="opaque",
        ),
    ]
    events: Annotated[
        list[dict[str, Any]],
        PydanticCollectionContract(
            "list",
            GRAPH_JSON_ARRAY_ITEMS,
            "position",
            ordering="numeric",
            byte_cap=GRAPH_RESPONSE_BYTES // 6,
            cursor_mode="next_integer",
            item_mode="opaque",
        ),
    ]
    prompt_summary: Annotated[
        dict[str, Any] | None,
        PydanticOpaqueJson(root_object_entry_cap=GRAPH_JSON_OBJECT_ENTRIES - 1),
    ]


@dataclass(frozen=True, slots=True)
class GraphReadBudget:
    """Machine-checked limits for one graph read boundary."""

    sql_row_cap: int
    decode_cap: int
    byte_cap: int
    string_byte_cap: int = GRAPH_STRING_BYTES
    object_entry_cap: int = GRAPH_JSON_OBJECT_ENTRIES
    array_item_cap: int = GRAPH_JSON_ARRAY_ITEMS
    depth_cap: int = GRAPH_JSON_DEPTH
    rendered_payload_byte_cap: int | None = None


@dataclass(frozen=True, slots=True)
class GraphReadContract:
    """Stable read contract owned by one disposable view or indexed fact source."""

    route_name: str
    budget: GraphReadBudget
    ordering_key: str
    cursor_field: str
    stale_policy: str
    owner_read_model_name: str

    @property
    def sql_row_cap(self) -> int:
        return self.budget.sql_row_cap

    @property
    def decode_cap(self) -> int:
        return self.budget.decode_cap

    @property
    def byte_cap(self) -> int:
        return self.budget.byte_cap


@dataclass(frozen=True, slots=True)
class BoundedGraphPage(Generic[T]):
    """One stable bounded page with explicit continuation metadata."""

    items: tuple[T, ...]
    truncated: bool
    total_known: int
    next_cursor: str | int | None


class GraphReadModelUnavailable(RuntimeError):
    """A requested current view is absent, corrupt, or behind authoritative events."""

    def __init__(
        self,
        run_id: str,
        owner_read_model_name: str,
        reason: str,
        *,
        current_position: int | None = None,
    ) -> None:
        self.run_id = run_id
        self.owner_read_model_name = owner_read_model_name
        self.reason = reason
        self.current_position = current_position
        super().__init__(
            f"graph read model unavailable for run {run_id}: {owner_read_model_name} ({reason})"
        )


class GraphExpectedPositionMismatch(RuntimeError):
    """A caller's graph read precondition no longer matches authority.

    This is deliberately distinct from a stale read model.  A stale owner can
    catch up to the requested position, whereas a graph that has advanced
    requires the caller to discard its assembled multi-view result and begin
    again from a new anchor position.
    """

    def __init__(self, run_id: str, expected_position: int, current_position: int) -> None:
        self.run_id = run_id
        self.expected_position = expected_position
        self.current_position = current_position
        super().__init__(
            "graph position precondition failed for "
            f"run {run_id}: expected {expected_position}, found {current_position}"
        )


def _contract(
    route_name: str,
    sql_rows: int,
    decoded_values: int,
    byte_cap: int,
    ordering_key: str,
    cursor_field: str,
    owner: str,
    *,
    rendered_payload_byte_cap: int | None = None,
) -> GraphReadContract:
    return GraphReadContract(
        route_name=route_name,
        budget=GraphReadBudget(
            sql_row_cap=sql_rows,
            decode_cap=decoded_values,
            byte_cap=byte_cap,
            rendered_payload_byte_cap=rendered_payload_byte_cap,
        ),
        ordering_key=ordering_key,
        cursor_field=cursor_field,
        stale_policy="read_model_unavailable",
        owner_read_model_name=owner,
    )


GRAPH_READ_CONTRACTS: Mapping[str, GraphReadContract] = MappingProxyType(
    {
        "graph": _contract(
            "/graph",
            1,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_projection_snapshot",
        ),
        "scheduler": _contract(
            "/scheduler",
            1,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_projection_snapshot",
        ),
        "decisions": _contract(
            "/decisions",
            1,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_projection_snapshot",
        ),
        "topology": _contract(
            "/topology",
            100,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_topology_view",
        ),
        "final_blockers": _contract(
            "/final-blockers",
            100,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_final_blockers_view",
        ),
        "regions": _contract(
            "/regions",
            100,
            0,
            GRAPH_RESPONSE_BYTES,
            "identity",
            "next_cursor",
            "graph_regions_view",
        ),
        "events_summary": _contract(
            "/events?payload_mode=summary",
            101,
            101,
            GRAPH_RESPONSE_BYTES,
            "position",
            "from_position",
            "graph_event_summaries",
            rendered_payload_byte_cap=GRAPH_EVENT_PAYLOAD_BYTES,
        ),
        "events_full": _contract(
            "/events?payload_mode=full",
            101,
            101,
            GRAPH_RESPONSE_BYTES,
            "position",
            "from_position",
            "events_v2",
            rendered_payload_byte_cap=GRAPH_EVENT_PAYLOAD_BYTES,
        ),
        "node_detail": _contract(
            "/nodes/{node_id}",
            51,
            50,
            GRAPH_RESPONSE_BYTES,
            "position",
            "event_position",
            "graph_node_detail_summaries",
        ),
        "file_state": _contract(
            "/file-state",
            101,
            100,
            GRAPH_RESPONSE_BYTES,
            "position",
            "from_position",
            "graph_file_state_index",
        ),
        "patches": _contract(
            "/patches",
            101,
            100,
            GRAPH_RESPONSE_BYTES,
            "position",
            "from_position",
            "graph_event_summaries",
        ),
        "evidence_digest": _contract(
            "/evidence-digest",
            100,
            100,
            GRAPH_RESPONSE_BYTES,
            "node_id",
            "next_cursor",
            "graph_node_detail_summaries",
        ),
        "artifact": _contract(
            "/artifacts/{sha}",
            1,
            1,
            1_048_576,
            "content_hash",
            "offset",
            "graph_artifact_references",
        ),
        "runtime": _contract(
            "graph-runtime",
            129,
            GRAPH_RUNTIME_TAIL_EVENTS,
            0,
            "position",
            "position",
            "graph_projection_checkpoint",
        ),
    }
)
graph_read_contracts = GRAPH_READ_CONTRACTS


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


_canonical_json_bytes = canonical_json_bytes


def bounded_json_is_partial(value: Any) -> bool:
    """Return whether a bounded JSON value carries nested truncation truth."""
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        if mapping.get("truncated") is True:
            return True
        contract = mapping.get(_READ_CONTRACT_KEY)
        if isinstance(contract, dict):
            typed_contract = cast(dict[str, Any], contract)
            if typed_contract.get("partial") is True or typed_contract.get("truncated") is True:
                return True
        return any(_bounded_json_is_partial(item) for item in mapping.values())
    if isinstance(value, list):
        return any(_bounded_json_is_partial(item) for item in cast(list[Any], value))
    return False


_bounded_json_is_partial = bounded_json_is_partial


def _archival_metadata(
    owner: str,
    original: Any,
    *,
    truncated: bool,
) -> dict[str, Any]:
    original_bytes = _canonical_json_bytes(original)
    if isinstance(original, dict):
        total_known = len(cast(dict[Any, Any], original))
    elif isinstance(original, (list, tuple)):
        total_known = len(cast(list[Any] | tuple[Any, ...], original))
    else:
        total_known = 1
    return {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "owner": owner,
        "truncated": truncated,
        "total_known": total_known,
        "next_cursor": f"sha256:{sha256(original_bytes).hexdigest()}" if truncated else None,
        "original_bytes": len(original_bytes) if truncated else None,
        "sha256": sha256(original_bytes).hexdigest() if truncated else None,
    }


def _bound_archival_value(
    value: Any,
    *,
    owner: str,
    path: str,
    string_bytes: int,
    array_items: int,
    object_entries: int,
    depth: int = 0,
    root: bool = False,
    metadata: dict[str, dict[str, Any]],
) -> tuple[Any, bool]:
    """Bound one archival entry while retaining JSON types required by routes.

    ``bound_graph_json`` deliberately represents a truncated list as an
    object containing value/hash metadata.  That is right for opaque JSON,
    but not for response-model fields such as ``record_ids: list[str]``.  The
    archival owner instead keeps the field's JSON shape and records equivalent
    metadata in a reserved envelope stripped before model validation.
    """
    if isinstance(value, str):
        if len(value.encode()) <= string_bytes:
            return value, False
        bounded = f"sha256:{sha256(value.encode()).hexdigest()}"
        metadata[path] = _archival_metadata(owner, value, truncated=True)
        return bounded, True
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if depth >= GRAPH_JSON_DEPTH:
        metadata[path] = _archival_metadata(owner, value, truncated=True)
        return None, True
    if isinstance(value, list):
        source = cast(list[Any], value)
        retained = source[:array_items]
        bounded_items: list[Any] = []
        truncated = len(source) > len(retained)
        for index, item in enumerate(retained):
            bounded, child_truncated = _bound_archival_value(
                item,
                owner=owner,
                path=f"{path}[{index}]",
                string_bytes=string_bytes,
                array_items=array_items,
                object_entries=object_entries,
                depth=depth + 1,
                metadata=metadata,
            )
            bounded_items.append(bounded)
            truncated = truncated or child_truncated
        if len(source) > len(retained):
            metadata[path] = _archival_metadata(owner, source, truncated=True)
        return bounded_items, truncated
    if isinstance(value, dict):
        source = cast(dict[str, Any], value)
        entries = list(source.items()) if root else sorted(source.items())[:object_entries]
        bounded_mapping: dict[str, Any] = {}
        truncated = len(entries) < len(source)
        for key, item in entries:
            bounded_key, key_truncated = _bound_archival_value(
                str(key),
                owner=owner,
                path=f"{path}.key",
                string_bytes=string_bytes,
                array_items=array_items,
                object_entries=object_entries,
                depth=depth + 1,
                metadata=metadata,
            )
            bounded, child_truncated = _bound_archival_value(
                item,
                owner=owner,
                path=f"{path}.{bounded_key}",
                string_bytes=string_bytes,
                array_items=array_items,
                object_entries=object_entries,
                depth=depth + 1,
                metadata=metadata,
            )
            bounded_mapping[str(bounded_key)] = bounded
            truncated = truncated or key_truncated or child_truncated
        if len(entries) < len(source):
            metadata[path] = _archival_metadata(owner, source, truncated=True)
        return bounded_mapping, truncated
    return _bound_archival_value(
        str(value),
        owner=owner,
        path=path,
        string_bytes=string_bytes,
        array_items=array_items,
        object_entries=object_entries,
        depth=depth,
        metadata=metadata,
    )


def bound_archival_payload(
    run_id: str,
    owner: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist one typed archival row under a hard individual byte budget."""
    existing_contract = payload.get(_ARCHIVAL_READ_CONTRACT_KEY)
    existing_fields: dict[str, dict[str, Any]] = {}
    existing_partial = False
    if isinstance(existing_contract, dict):
        typed_contract = cast(dict[str, Any], existing_contract)
        raw_fields = typed_contract.get("fields")
        if isinstance(raw_fields, dict):
            existing_fields = {
                str(path): dict(cast(dict[str, Any], metadata))
                for path, metadata in cast(dict[Any, Any], raw_fields).items()
                if isinstance(metadata, dict)
            }
        existing_partial = typed_contract.get("partial") is True
    source_payload = {
        key: value for key, value in payload.items() if key != _ARCHIVAL_READ_CONTRACT_KEY
    }
    candidates = (
        (GRAPH_STRING_BYTES, GRAPH_JSON_ARRAY_ITEMS, GRAPH_JSON_OBJECT_ENTRIES),
        (1_024, 20, 16),
        (256, 5, 8),
        (64, 1, 4),
    )
    for string_bytes, array_items, object_entries in candidates:
        fields = {path: dict(metadata) for path, metadata in existing_fields.items()}
        bounded, partial = _bound_archival_value(
            source_payload,
            owner=owner,
            path="$",
            string_bytes=string_bytes,
            array_items=array_items,
            object_entries=object_entries,
            root=True,
            metadata=fields,
        )
        typed = cast(dict[str, Any], bounded)
        if partial or existing_partial:
            typed[_ARCHIVAL_READ_CONTRACT_KEY] = {
                "revision": GRAPH_READ_CONTRACT_REVISION,
                "partial": True,
                "fields": fields,
            }
        if len(_canonical_json_bytes(typed)) <= GRAPH_ARCHIVAL_ENTRY_BYTES:
            return typed
    # The root only contains route-required fields and bounded scalar values;
    # reaching this branch signals a malformed owner rather than silently
    # storing an entry the public byte contract can never serve.
    raise GraphReadModelUnavailable(run_id, owner, "entry_exceeds_byte_cap")


_bound_archival_payload = bound_archival_payload


def json_utf8_byte_length(value: Any) -> Any:
    """Return the database UTF-8 byte length of a JSON text expression.

    SQLite's ``length(text)`` counts characters, which lets a non-ASCII body
    pass a nominal byte budget and then be decoded into Python.  Casting to a
    binary value makes SQLite count bytes and is also the portable SQLAlchemy
    representation of the on-wire JSON body we are about to decode.
    """
    return func.length(sql_cast(value, LargeBinary))


_json_utf8_byte_length = json_utf8_byte_length


@cache
def _extracting_statement(fields: tuple[str, ...]) -> Select[Any]:
    """Select ``fields`` of a run's events. Building this costs more than running it."""
    payload_selects = [
        func.json_extract(EventV2Model.payload, f"$.payload.{field}").label(f"__payload_{field}")
        for field in fields
    ]
    payload_type_selects = [
        func.json_type(EventV2Model.payload, f"$.payload.{field}").label(f"__payload_type_{field}")
        for field in fields
    ]
    nested_payload_selects = [
        case(
            (
                and_(
                    EventV2Model.event_type == "output_record_accepted",
                    func.json_extract(EventV2Model.payload, "$.payload.record_type")
                    == "decision_answer",
                ),
                func.json_extract(EventV2Model.payload, "$.payload.schema_version"),
            ),
            else_=None,
        ).label("__decision_answer_schema_version"),
        func.json_extract(EventV2Model.payload, "$.payload.value.status").label("__value_status"),
        func.json_extract(EventV2Model.payload, "$.payload.value.classification").label(
            "__value_classification"
        ),
        func.json_extract(EventV2Model.payload, "$.payload.value.outcome").label("__value_outcome"),
        func.json_extract(EventV2Model.payload, "$.payload.value.grades").label("__value_grades"),
        func.json_extract(EventV2Model.payload, "$.payload.value.reason").label("__value_reason"),
        *[
            func.json_extract(EventV2Model.payload, f"$.payload.value.{field}").label(
                f"__decision_value_{field}"
            )
            for field in DECISION_RECORD_VALUE_FIELDS
        ],
    ]
    return (
        select(
            EventV2Model.event_type,
            EventV2Model.version,
            EventV2Model.timestamp,
            func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
            func.json_extract(EventV2Model.payload, "$.causation_id").label("causation_id"),
            func.json_extract(EventV2Model.payload, "$.correlation_id").label("correlation_id"),
            *payload_selects,
            *payload_type_selects,
            *nested_payload_selects,
        )
        .where(EventV2Model.aggregate_id == bindparam("aggregate_id"))
        .where(EventV2Model.version >= bindparam("from_position"))
        .order_by(EventV2Model.version)
        .limit(bindparam("row_limit", type_=Integer))
    )


@cache
def _compatibility_compacted_event_json() -> Any:
    """Return a SQL-only compacted envelope for bounded legacy reads.

    The original JSON remains canonical in ``events_v2``.  Importantly, this
    expression transforms legacy oversized values inside SQLite, so the raw
    body never crosses into Python before the byte contract is checked.
    """
    runner_compacted = func.json_remove(
        EventV2Model.payload,
        *_RUNNER_CACHE_CARRIER_PATHS,
    )
    cache_authority_hash_type = func.json_type(
        EventV2Model.payload, "$.payload.cache_authority_hash"
    )
    cache_status_evidence_type = func.json_type(
        EventV2Model.payload, "$.payload.cache_status_evidence"
    )
    legacy_cache_root_paths_type = func.json_type(
        EventV2Model.payload, "$.payload.legacy_cache_root_paths"
    )
    legacy_cache_root_paths_length = func.json_array_length(
        EventV2Model.payload, "$.payload.legacy_cache_root_paths"
    )
    # A hash-bound event with retained status evidence can deterministically
    # re-derive typed cache roots from the routine-owned authority snapshot.
    # Pre-authority events carried string roots as the only authority record;
    # compacting those (or any explicit legacy-root list) would silently turn
    # real recovery authority into an empty set.
    runner_cache_carriers_are_redundant = and_(
        cache_authority_hash_type == "text",
        cache_status_evidence_type == "array",
        or_(
            legacy_cache_root_paths_type.is_(None),
            legacy_cache_root_paths_type == "null",
            and_(
                legacy_cache_root_paths_type == "array",
                legacy_cache_root_paths_length == 0,
            ),
        ),
    )
    outer_paths = func.json_each(
        func.coalesce(func.json_extract(EventV2Model.payload, "$.payload.paths"), "[]")
    ).table_valued("key", "value")
    non_cache_outer_paths = (
        select(func.coalesce(func.json_group_array(func.json(outer_paths.c.value)), "[]"))
        .select_from(outer_paths)
        .where(
            or_(
                func.json_extract(outer_paths.c.value, "$.classification").is_(None),
                func.json_extract(outer_paths.c.value, "$.classification") != "tool_cache",
            )
        )
        .correlate(EventV2Model)
        .scalar_subquery()
    )
    outer_file_state_compacted = func.json_set(
        EventV2Model.payload,
        "$.payload.paths",
        func.json(non_cache_outer_paths),
    )
    nested_paths_type = func.json_type(EventV2Model.payload, "$.payload.payload.paths")
    nested_paths = func.json_each(
        func.coalesce(
            func.json_extract(EventV2Model.payload, "$.payload.payload.paths"),
            "[]",
        )
    ).table_valued("key", "value")
    non_cache_nested_paths = (
        select(func.coalesce(func.json_group_array(func.json(nested_paths.c.value)), "[]"))
        .select_from(nested_paths)
        .where(
            or_(
                func.json_extract(nested_paths.c.value, "$.classification").is_(None),
                func.json_extract(nested_paths.c.value, "$.classification") != "tool_cache",
            )
        )
        .correlate(EventV2Model)
        .scalar_subquery()
    )
    file_state_compacted = case(
        (
            nested_paths_type == "array",
            func.json_set(
                outer_file_state_compacted,
                "$.payload.payload.paths",
                func.json(non_cache_nested_paths),
            ),
        ),
        else_=outer_file_state_compacted,
    )
    return case(
        (
            and_(
                EventV2Model.event_type.in_(_RUNNER_CACHE_CARRIER_EVENT_TYPES),
                runner_cache_carriers_are_redundant,
            ),
            runner_compacted,
        ),
        (EventV2Model.event_type == "file_state_accepted", file_state_compacted),
        else_=EventV2Model.payload,
    )


def _truncated_json_value(value: Any, bounded_value: Any) -> dict[str, Any]:
    original = _canonical_json_bytes(value)
    return {
        "value": bounded_value,
        "truncated": True,
        "original_bytes": len(original),
        "sha256": sha256(original).hexdigest(),
    }


def _normalize_graph_json(
    value: Any,
    budget: GraphReadBudget,
    depth: int,
    *,
    embed_metadata: bool,
    root_object_entry_cap: int | None,
    root_array_item_cap: int | None,
) -> tuple[Any, bool]:
    if isinstance(value, str):
        encoded = value.encode()
        if len(encoded) <= budget.string_byte_cap:
            return value, False
        digest = sha256(encoded).hexdigest()
        bounded = f"sha256:{digest}"
        return (
            _truncated_json_value(value, bounded) if embed_metadata else bounded,
            True,
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if depth >= budget.depth_cap:
        return (_truncated_json_value(value, None) if embed_metadata else None), True
    if isinstance(value, dict):
        source = cast(dict[Any, Any], value)
        items = sorted(source.items(), key=lambda item: str(item[0]))
        entry_cap = (
            root_object_entry_cap
            if depth == 0 and root_object_entry_cap is not None
            else budget.object_entry_cap
        )
        retained = items[:entry_cap]
        normalized: dict[str, Any] = {}
        nested_truncated = False
        for raw_key, raw_value in retained:
            key = str(raw_key)
            key_bytes = key.encode()
            if len(key_bytes) > budget.string_byte_cap:
                digest = sha256(key_bytes).hexdigest()
                key = f"sha256:{digest}"
                nested_truncated = True
            child, child_truncated = _normalize_graph_json(
                raw_value,
                budget,
                depth + 1,
                embed_metadata=True,
                root_object_entry_cap=root_object_entry_cap,
                root_array_item_cap=root_array_item_cap,
            )
            normalized[key] = child
            nested_truncated = nested_truncated or child_truncated
        if len(items) > entry_cap:
            return (
                _truncated_json_value(value, normalized) if embed_metadata else normalized,
                True,
            )
        return normalized, nested_truncated
    if isinstance(value, (list, tuple)):
        source = list(cast(list[Any] | tuple[Any, ...], value))
        item_cap = (
            root_array_item_cap
            if depth == 0 and root_array_item_cap is not None
            else budget.array_item_cap
        )
        normalized_items: list[Any] = []
        nested_truncated = False
        for item in source[:item_cap]:
            child, child_truncated = _normalize_graph_json(
                item,
                budget,
                depth + 1,
                embed_metadata=True,
                root_object_entry_cap=root_object_entry_cap,
                root_array_item_cap=root_array_item_cap,
            )
            normalized_items.append(child)
            nested_truncated = nested_truncated or child_truncated
        if len(source) > item_cap:
            return (
                _truncated_json_value(value, normalized_items)
                if embed_metadata
                else normalized_items,
                True,
            )
        return normalized_items, nested_truncated
    rendered = str(value)
    return _normalize_graph_json(
        rendered,
        budget,
        depth,
        embed_metadata=embed_metadata,
        root_object_entry_cap=root_object_entry_cap,
        root_array_item_cap=root_array_item_cap,
    )


def bound_graph_json(
    value: Any,
    budget: GraphReadBudget | None = None,
    *,
    root_object_entry_cap: int | None = None,
    root_array_item_cap: int | None = None,
) -> dict[str, Any]:
    """Return a deterministic bounded JSON value and exact truncation metadata."""
    selected = budget or GraphReadBudget(0, 0, GRAPH_RESPONSE_BYTES)
    normalized, truncated = _normalize_graph_json(
        value,
        selected,
        0,
        embed_metadata=False,
        root_object_entry_cap=root_object_entry_cap,
        root_array_item_cap=root_array_item_cap,
    )
    original = _canonical_json_bytes(value) if truncated else b""
    return {
        "value": normalized,
        "truncated": truncated,
        "original_bytes": len(original) if truncated else None,
        "sha256": sha256(original).hexdigest() if truncated else None,
    }


def _bounded_meta(
    owner: str,
    original: Any,
    bounded: Any,
    result: dict[str, Any],
) -> dict[str, Any]:
    if isinstance(original, dict):
        source_mapping = cast(dict[Any, Any], original)
        total_known = len(source_mapping)
        identities = sorted(str(key) for key in cast(dict[Any, Any], bounded))
    elif isinstance(original, (list, tuple)):
        source_sequence = cast(list[Any] | tuple[Any, ...], original)
        total_known = len(source_sequence)
        identities = [str(item) for item in cast(list[Any] | tuple[Any, ...], bounded)]
    else:
        total_known = 1
        identities = []
    return {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "owner": owner,
        "truncated": bool(result["truncated"]),
        "total_known": total_known,
        "next_cursor": identities[-1] if result["truncated"] and identities else None,
        "original_bytes": result["original_bytes"],
        "sha256": result["sha256"],
    }


def _bounded_event_payload_for_storage(payload: dict[str, Any]) -> dict[str, Any]:
    budget = GRAPH_READ_CONTRACTS["events_summary"].budget
    result = bound_graph_json(
        payload,
        budget,
        root_object_entry_cap=GRAPH_JSON_OBJECT_ENTRIES - 1,
    )
    bounded = cast(dict[str, Any], result["value"])
    bounded[_READ_CONTRACT_KEY] = _bounded_meta(
        "events_summary",
        payload,
        bounded,
        result,
    )
    rendered_cap = budget.rendered_payload_byte_cap or GRAPH_EVENT_PAYLOAD_BYTES
    if len(_canonical_json_bytes(bounded)) <= rendered_cap:
        return bounded
    retained_keys = (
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
    compact = {key: bounded[key] for key in retained_keys if key in bounded}
    original = _canonical_json_bytes(payload)
    compact[_READ_CONTRACT_KEY] = {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "owner": "events_summary",
        "truncated": True,
        "total_known": len(payload),
        "next_cursor": None,
        "original_bytes": len(original),
        "sha256": sha256(original).hexdigest(),
    }
    return compact


def retained_cursor(value: Any) -> str | int | None:
    if isinstance(value, dict):
        keys = list(cast(dict[str, Any], value))
        return keys[-1] if keys else None
    if not isinstance(value, list) or not value:
        return None
    item = cast(list[Any], value)[-1]
    if isinstance(item, (str, int)) and not isinstance(item, bool):
        return item
    if isinstance(item, dict):
        entry = cast(dict[str, Any], item)
        for key in ("record_id", "lease_id", "node_id", "event_id", "position"):
            identity = entry.get(key)
            if isinstance(identity, (str, int)) and not isinstance(identity, bool):
                return identity
    return None


_retained_cursor = retained_cursor


def _field_collection_contract(field: Any) -> PydanticCollectionContract | None:
    return next(
        (item for item in field.metadata if isinstance(item, PydanticCollectionContract)),
        None,
    )


def _field_opaque_contract(field: Any) -> PydanticOpaqueJson | None:
    return next(
        (item for item in field.metadata if isinstance(item, PydanticOpaqueJson)),
        None,
    )


def _annotation_model(annotation: Any) -> type[BaseModel] | None:
    candidates = (annotation, *get_args(annotation))
    for candidate in candidates:
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _collection_item_annotation(annotation: Any) -> Any:
    candidates = (annotation, *get_args(annotation))
    for candidate in candidates:
        if get_origin(candidate) in (list, dict):
            arguments = get_args(candidate)
            return arguments[-1] if arguments else Any
    return Any


def _typed_collection_identity(
    value: Any,
    contract: PydanticCollectionContract,
) -> str | int:
    if contract.stable_identity in {"self", "key"}:
        identity = value
    elif isinstance(value, BaseModel):
        identity = getattr(value, contract.stable_identity, "")
    elif isinstance(value, dict):
        identity = cast(dict[str, Any], value).get(contract.stable_identity, "")
    else:
        identity = ""
    if contract.ordering == "numeric":
        if isinstance(identity, int) and not isinstance(identity, bool):
            return identity
        raise TypeError(
            f"{contract.stable_identity!r} must be an integer for numeric collection ordering"
        )
    return str(identity)


def _typed_collection_metadata(
    owner: str,
    original: Any,
    bounded: Any,
    *,
    truncated: bool,
    contract: PydanticCollectionContract | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "truncated": truncated,
        "original_bytes": None,
        "sha256": None,
    }
    if truncated:
        original_bytes = _canonical_json_bytes(original)
        result["original_bytes"] = len(original_bytes)
        result["sha256"] = sha256(original_bytes).hexdigest()
    metadata = _bounded_meta(owner, original, bounded, result)
    if truncated and contract is not None and contract.continuation:
        if isinstance(bounded, dict) and bounded:
            metadata["next_cursor"] = list(cast(dict[str, Any], bounded))[-1]
        elif isinstance(bounded, list) and bounded:
            metadata["next_cursor"] = _typed_collection_identity(
                cast(list[Any], bounded)[-1], contract
            )
            if contract.cursor_mode == "next_integer":
                cursor = metadata["next_cursor"]
                if isinstance(cursor, int) and not isinstance(cursor, bool):
                    metadata["next_cursor"] = cursor + 1
        if metadata["next_cursor"] is None:
            digest = cast(str, metadata["sha256"])
            metadata["next_cursor"] = f"sha256:{digest}"
    return metadata


def _aggregate_continuation_token(cursors: list[tuple[str, str | int]]) -> str:
    """Identify a multi-field continuation without pretending it is one field cursor."""
    digest = sha256(_canonical_json_bytes(cursors)).hexdigest()
    return f"aggregate:sha256:{digest}"


def _field_metadata_cursor(fields: dict[str, Any]) -> str | int | None:
    cursors = [
        (path, cursor)
        for path, raw in sorted(fields.items())
        if isinstance(raw, dict)
        and cast(dict[str, Any], raw).get("truncated") is True
        and isinstance(
            cursor := cast(dict[str, Any], raw).get("next_cursor"),
            (str, int),
        )
        and not isinstance(cursor, bool)
    ]
    if not cursors:
        return None
    unique = {cursor for _, cursor in cursors}
    if len(unique) == 1:
        return cursors[0][1]
    return _aggregate_continuation_token(cursors)


def _normalize_typed_value(
    value: Any,
    annotation: Any,
    budget: GraphReadBudget,
    *,
    owner: str,
) -> tuple[Any, bool, dict[str, dict[str, Any]]]:
    model_type = _annotation_model(annotation)
    if model_type is not None and value is not None:
        instance = value if isinstance(value, model_type) else model_type.model_validate(value)
        return _normalize_typed_model(instance, budget, owner=owner)
    origin = get_origin(annotation)
    if origin in {list, tuple}:
        source = list(cast(list[Any] | tuple[Any, ...], value or []))
        item_args = get_args(annotation)
        item_annotation = item_args[0] if item_args else Any
        bounded_items: list[Any] = []
        nested_metadata: dict[str, dict[str, Any]] = {}
        for index, item in enumerate(source[: budget.array_item_cap]):
            normalized, _, child_metadata = _normalize_typed_value(
                item,
                item_annotation,
                budget,
                owner=f"{owner}.{index}",
            )
            bounded_items.append(normalized)
            nested_metadata.update(
                {f"{index}.{path}": metadata for path, metadata in child_metadata.items()}
            )
        truncated = len(source) > len(bounded_items)
        if truncated:
            nested_metadata["$"] = _typed_collection_metadata(
                owner,
                source,
                bounded_items,
                truncated=True,
                contract=_list_contract(budget.array_item_cap, "self"),
            )
        return bounded_items, truncated, nested_metadata
    normalized, truncated = _normalize_graph_json(
        value,
        budget,
        1,
        embed_metadata=True,
        root_object_entry_cap=None,
        root_array_item_cap=None,
    )
    return normalized, truncated, {}


def _normalize_typed_collection(
    value: Any,
    annotation: Any,
    contract: PydanticCollectionContract,
    budget: GraphReadBudget,
    *,
    owner: str,
) -> tuple[Any, dict[str, Any], dict[str, dict[str, Any]]]:
    item_annotation = _collection_item_annotation(annotation)
    nested_metadata: dict[str, dict[str, Any]] = {}
    bounded: dict[str, Any] | list[Any]
    if contract.shape == "map":
        source = cast(dict[str, Any], value or {})
        ordered = {key: source[key] for key in sorted(source)}
        retained_items = list(ordered.items())[: contract.max_items]
        bounded = {}
        for key, item in retained_items:
            if contract.item_mode == "opaque":
                normalized, child_metadata = deepcopy(item), {}
            else:
                normalized, _, child_metadata = _normalize_typed_value(
                    item,
                    item_annotation,
                    budget,
                    owner=f"{owner}.{key}",
                )
            bounded[key] = normalized
            nested_metadata.update(
                {
                    f"{key}.{path}": metadata
                    for path, metadata in child_metadata.items()
                    if metadata.get("truncated") is True
                }
            )
        original: Any = {
            key: item.model_dump(mode="python", exclude_unset=True)
            if isinstance(item, BaseModel)
            else item
            for key, item in ordered.items()
        }
        count_truncated = len(ordered) > contract.max_items
    else:
        source_items = list(cast(list[Any], value or []))
        ordered_items = sorted(
            source_items,
            key=lambda item: _typed_collection_identity(item, contract),
        )
        bounded_items: list[Any] = []
        for index, item in enumerate(ordered_items[: contract.max_items]):
            identity = _typed_collection_identity(item, contract) or str(index)
            if contract.item_mode == "opaque":
                normalized, child_metadata = deepcopy(item), {}
            else:
                normalized, _, child_metadata = _normalize_typed_value(
                    item,
                    item_annotation,
                    budget,
                    owner=f"{owner}.{identity}",
                )
            bounded_items.append(normalized)
            nested_metadata.update(
                {
                    f"{identity}.{path}": metadata
                    for path, metadata in child_metadata.items()
                    if metadata.get("truncated") is True
                }
            )
        original = [
            item.model_dump(mode="python", exclude_unset=True)
            if isinstance(item, BaseModel)
            else item
            for item in ordered_items
        ]
        bounded = bounded_items
        count_truncated = len(ordered_items) > contract.max_items
    if contract.byte_cap is not None:
        while bounded and len(_canonical_json_bytes(bounded)) > contract.byte_cap:
            if isinstance(bounded, dict):
                bounded.pop(next(reversed(bounded)))
            else:
                bounded.pop()
            count_truncated = True
    metadata = _typed_collection_metadata(
        owner,
        original,
        bounded,
        truncated=count_truncated,
        contract=contract,
    )
    return bounded, metadata, nested_metadata


def _normalize_typed_model(
    instance: BaseModel,
    budget: GraphReadBudget,
    *,
    owner: str,
) -> tuple[dict[str, Any], bool, dict[str, dict[str, Any]]]:
    normalized: dict[str, Any] = {}
    field_metadata: dict[str, dict[str, Any]] = {}
    any_truncated = False
    for field_name, field in type(instance).model_fields.items():
        value = getattr(instance, field_name)
        if value is None and field_name not in instance.model_fields_set:
            continue
        contract = _field_collection_contract(field)
        if contract is not None:
            bounded, metadata, nested = _normalize_typed_collection(
                value,
                field.annotation,
                contract,
                budget,
                owner=f"{owner}.{field_name}",
            )
            normalized[field_name] = bounded
            field_metadata[field_name] = metadata
            field_metadata.update({f"{field_name}.{key}": item for key, item in nested.items()})
            any_truncated = (
                any_truncated
                or metadata["truncated"]
                or any(item.get("truncated") is True for item in nested.values())
            )
            continue
        model_type = _annotation_model(field.annotation)
        if model_type is not None and value is not None:
            child, child_truncated, child_metadata = _normalize_typed_model(
                value if isinstance(value, BaseModel) else model_type.model_validate(value),
                budget,
                owner=f"{owner}.{field_name}",
            )
            normalized[field_name] = child
            field_metadata.update(
                {f"{field_name}.{key}": item for key, item in child_metadata.items()}
            )
            any_truncated = any_truncated or child_truncated
            continue
        opaque_contract = _field_opaque_contract(field)
        if opaque_contract is not None:
            result = bound_graph_json(
                value or {},
                budget,
                root_object_entry_cap=opaque_contract.root_object_entry_cap,
            )
            normalized[field_name] = result["value"]
            field_meta = _bounded_meta(
                f"{owner}.{field_name}",
                value or {},
                result["value"],
                result,
            )
            if field_meta["truncated"] and opaque_contract.continuation:
                field_meta["next_cursor"] = f"sha256:{field_meta['sha256']}"
            field_metadata[field_name] = field_meta
            any_truncated = any_truncated or bool(result["truncated"])
            continue
        result = bound_graph_json(value, budget)
        normalized[field_name] = result["value"]
        any_truncated = any_truncated or bool(result["truncated"])
    for extra_name in sorted(instance.model_extra or {}):
        normalized[extra_name] = deepcopy(cast(dict[str, Any], instance.model_extra)[extra_name])
    return normalized, any_truncated, field_metadata


def _bounded_pydantic_owner_for_storage(
    value: dict[str, Any],
    model_type: type[BaseModel],
    owner: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    budget = GRAPH_READ_CONTRACTS[owner].budget
    instance = model_type.model_validate(value)
    normalized: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    for field_name, field in model_type.model_fields.items():
        raw_value = getattr(instance, field_name)
        contract = _field_collection_contract(field)
        if contract is not None:
            bounded, field_meta, nested_fields = _normalize_typed_collection(
                raw_value,
                field.annotation,
                contract,
                budget,
                owner=owner,
            )
            normalized[field_name] = bounded
            if nested_fields:
                field_meta["fields"] = nested_fields
                if any(item.get("truncated") is True for item in nested_fields.values()):
                    original_value: Any = raw_value
                    if isinstance(raw_value, list):
                        original_value = [
                            item.model_dump(mode="python", exclude_unset=True)
                            if isinstance(item, BaseModel)
                            else item
                            for item in cast(list[Any], raw_value)
                        ]
                    _mark_owner_collection_truncated(field_meta, original_value, bounded)
                    field_meta["next_cursor"] = _field_metadata_cursor(nested_fields)
            metadata[field_name] = field_meta
            continue
        nested_model = _annotation_model(field.annotation)
        if nested_model is not None and raw_value is not None:
            child, child_truncated, child_fields = _normalize_typed_model(
                raw_value,
                budget,
                owner=field_name,
            )
            normalized[field_name] = child
            raw_child = raw_value.model_dump(mode="python")
            owner_meta = _typed_collection_metadata(
                owner,
                raw_child,
                child,
                truncated=child_truncated,
            )
            owner_meta["fields"] = child_fields
            owner_meta["next_cursor"] = _field_metadata_cursor(child_fields)
            metadata[field_name] = owner_meta
            continue
        opaque_contract = _field_opaque_contract(field)
        if opaque_contract is not None:
            result = bound_graph_json(
                raw_value or {},
                budget,
                root_object_entry_cap=opaque_contract.root_object_entry_cap,
            )
            normalized[field_name] = result["value"]
            metadata[field_name] = _bounded_meta(
                owner,
                raw_value or {},
                result["value"],
                result,
            )
            if metadata[field_name]["truncated"] and opaque_contract.continuation:
                metadata[field_name]["next_cursor"] = f"sha256:{metadata[field_name]['sha256']}"
            continue
        result = bound_graph_json(raw_value, budget)
        normalized[field_name] = result["value"]
    for extra_name in sorted(instance.model_extra or {}):
        normalized[extra_name] = deepcopy(cast(dict[str, Any], instance.model_extra)[extra_name])
    return normalized, metadata


@dataclass(frozen=True, slots=True)
class _WholeOwnerPackTarget:
    """One independently pageable collection inside a persisted read-model owner."""

    path: tuple[str, ...]
    owner: str
    field: str | None = None
    reserved_keys: frozenset[str] = frozenset()
    opaque: PydanticOpaqueJson | None = None


def _pydantic_pack_targets(
    model_type: type[BaseModel],
    *,
    path: tuple[str, ...] = (),
    owner: str | None = None,
    field_prefix: str = "",
) -> tuple[_WholeOwnerPackTarget, ...]:
    """Derive byte-pack candidates solely from Pydantic field annotations."""
    targets: list[_WholeOwnerPackTarget] = []
    for field_name, field in model_type.model_fields.items():
        field_path = (*path, field_name)
        field_owner = owner or field_name
        nested_name = f"{field_prefix}.{field_name}" if field_prefix else field_name
        if _field_collection_contract(field) is not None:
            targets.append(
                _WholeOwnerPackTarget(
                    path=field_path,
                    owner=field_owner,
                    field=None if owner is None else nested_name,
                )
            )
            continue
        opaque_contract = _field_opaque_contract(field)
        if opaque_contract is not None and opaque_contract.collapse_when_owner_exceeds:
            targets.append(
                _WholeOwnerPackTarget(
                    path=field_path,
                    owner=field_owner,
                    reserved_keys=frozenset({_READ_CONTRACT_KEY}),
                    opaque=opaque_contract,
                )
            )
            continue
        nested_model = _annotation_model(field.annotation)
        if nested_model is not None:
            targets.extend(
                _pydantic_pack_targets(
                    nested_model,
                    path=field_path,
                    owner=field_owner,
                    field_prefix="" if owner is None else nested_name,
                )
            )
    return tuple(targets)


def _value_at_path(root: dict[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = root
    for key in path:
        if not isinstance(value, dict):
            return None
        value = cast(dict[str, Any], value).get(key)
    return value


def _set_value_at_path(root: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    owner: dict[str, Any] = root
    for key in path[:-1]:
        child = owner.get(key)
        if not isinstance(child, dict):
            return
        owner = cast(dict[str, Any], child)
    owner[path[-1]] = value


def _drop_collection_tail(value: Any, reserved_keys: frozenset[str]) -> Any:
    if isinstance(value, dict):
        source = cast(dict[str, Any], value)
        content_keys = sorted(key for key in source if key not in reserved_keys)
        if not content_keys:
            return source
        retained = {key: source[key] for key in content_keys[:-1]}
        retained.update({key: source[key] for key in sorted(reserved_keys) if key in source})
        return retained
    if isinstance(value, list):
        return list(cast(list[Any], value)[:-1])
    return value


def _collection_content(value: Any, reserved_keys: frozenset[str]) -> Any:
    if not reserved_keys or not isinstance(value, dict):
        return value
    source = cast(dict[str, Any], value)
    return {key: source[key] for key in sorted(source) if key not in reserved_keys}


def _owner_collection_value(payload: dict[str, Any], owner: str) -> Any:
    value = _value_at_path(payload, (owner,))
    if not isinstance(value, dict):
        return value
    reserved_keys = {_READ_CONTRACT_KEY}
    return {
        key: item
        for key, item in sorted(cast(dict[str, Any], value).items())
        if key not in reserved_keys
    }


def _mark_owner_collection_truncated(
    metadata: dict[str, Any],
    original: Any,
    retained: Any,
) -> None:
    already_truncated = metadata.get("truncated") is True
    original_bytes = _canonical_json_bytes(original)
    stored_original_bytes = metadata.get("original_bytes")
    stored_digest = metadata.get("sha256")
    metadata.update(
        {
            "truncated": True,
            "next_cursor": _retained_cursor(retained),
            "original_bytes": (
                stored_original_bytes
                if already_truncated and isinstance(stored_original_bytes, int)
                else len(original_bytes)
            ),
            "sha256": (
                stored_digest
                if already_truncated and isinstance(stored_digest, str)
                else sha256(original_bytes).hexdigest()
            ),
        }
    )


def _refresh_owner_cursor(metadata: dict[str, Any]) -> None:
    raw_fields = metadata.get("fields")
    if isinstance(raw_fields, dict):
        metadata["next_cursor"] = _field_metadata_cursor(cast(dict[str, Any], raw_fields))


def _opaque_continuation_value(value: Any, metadata: dict[str, Any]) -> dict[str, Any]:
    continuation = metadata.get("next_cursor")
    if not isinstance(continuation, (str, int)) or isinstance(continuation, bool):
        digest = metadata.get("sha256")
        if isinstance(digest, str):
            continuation = f"sha256:{digest}"
            metadata["next_cursor"] = continuation
    contract = (
        cast(dict[str, Any], value).get(_READ_CONTRACT_KEY) if isinstance(value, dict) else None
    )
    result: dict[str, Any] = {
        "value": {},
        "truncated": True,
        "total_known": metadata.get("total_known", 0),
        "next_cursor": continuation,
        "original_bytes": metadata.get("original_bytes"),
        "sha256": metadata.get("sha256"),
    }
    if isinstance(contract, dict):
        result[_READ_CONTRACT_KEY] = contract
    return result


def _fresh_field_metadata(owner: str, field: str, original: Any) -> dict[str, Any]:
    if isinstance(original, dict):
        total_known = len(cast(dict[str, Any], original))
    elif isinstance(original, list):
        total_known = len(cast(list[Any], original))
    else:
        total_known = 1
    return {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "owner": f"{owner}.{field}",
        "truncated": False,
        "total_known": total_known,
        "next_cursor": None,
        "original_bytes": None,
        "sha256": None,
    }


def _target_metadata(
    collections: dict[str, Any],
    target: _WholeOwnerPackTarget,
    original: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw_owner_metadata = collections.get(target.owner)
    if not isinstance(raw_owner_metadata, dict):
        return None, None
    owner_metadata = cast(dict[str, Any], raw_owner_metadata)
    if target.field is None:
        return owner_metadata, owner_metadata
    raw_fields = owner_metadata.setdefault("fields", {})
    if not isinstance(raw_fields, dict):
        raw_fields = {}
        owner_metadata["fields"] = raw_fields
    fields = cast(dict[str, Any], raw_fields)
    raw_field_metadata = fields.get(target.field)
    if not isinstance(raw_field_metadata, dict):
        raw_field_metadata = _fresh_field_metadata(target.owner, target.field, original)
        fields[target.field] = raw_field_metadata
    return owner_metadata, cast(dict[str, Any], raw_field_metadata)


def _pack_whole_owner_payload(
    payload: dict[str, Any],
    collections: dict[str, Any],
    targets: tuple[_WholeOwnerPackTarget, ...],
) -> dict[str, Any]:
    """Trim any declared collection until the complete persisted owner is bounded.

    Values are removed only from the lexical tail of mappings or the ordered tail
    of lists. The largest remaining collection is trimmed first, with its canonical
    path as the stable tie-breaker. Originals are captured before packing so field
    and owner integrity metadata always describes the pre-pack value.
    """
    packed = deepcopy(payload)
    packed_collections = _read_contract_collections(packed, collections)
    # Metadata lives beside the collections, never in them, so this loop leaves
    # every original value unchanged.
    for target in targets:
        value = _value_at_path(packed, target.path)
        _target_metadata(
            packed_collections, target, _collection_content(value, target.reserved_keys)
        )
    if len(_canonical_json_bytes(packed)) <= GRAPH_RESPONSE_BYTES:
        return packed

    originals = {
        target.path: deepcopy(
            _collection_content(_value_at_path(packed, target.path), target.reserved_keys)
        )
        for target in targets
    }
    owner_originals = {
        target.owner: deepcopy(_owner_collection_value(packed, target.owner)) for target in targets
    }
    while len(_canonical_json_bytes(packed)) > GRAPH_RESPONSE_BYTES:
        candidates: list[tuple[int, str, _WholeOwnerPackTarget]] = []
        for target in targets:
            value = _value_at_path(packed, target.path)
            if target.opaque is not None:
                if not isinstance(value, dict):
                    continue
                opaque_value = cast(dict[str, Any], value)
                if opaque_value.get("truncated") is True and opaque_value.get("value") == {}:
                    continue
                candidate_retained: Any = {}
            else:
                candidate_retained = _drop_collection_tail(value, target.reserved_keys)
            if candidate_retained == value:
                continue
            candidates.append((len(_canonical_json_bytes(value)), ".".join(target.path), target))
        if not candidates:
            break
        _, _, selected = max(candidates)
        current_value = _value_at_path(packed, selected.path)
        retained: Any = (
            {}
            if selected.opaque is not None
            else _drop_collection_tail(current_value, selected.reserved_keys)
        )
        retained_content = _collection_content(retained, selected.reserved_keys)
        owner_metadata, field_metadata = _target_metadata(
            packed_collections,
            selected,
            originals[selected.path],
        )
        if field_metadata is not None:
            _mark_owner_collection_truncated(
                field_metadata,
                originals[selected.path],
                retained_content,
            )
            if selected.opaque is not None:
                digest = field_metadata.get("sha256")
                if isinstance(digest, str):
                    field_metadata["next_cursor"] = f"sha256:{digest}"
                retained = _opaque_continuation_value(current_value, field_metadata)
        _set_value_at_path(packed, selected.path, retained)
        if owner_metadata is not None and owner_metadata is not field_metadata:
            retained_owner = _owner_collection_value(packed, selected.owner)
            _mark_owner_collection_truncated(
                owner_metadata,
                owner_originals[selected.owner],
                retained_owner,
            )
            _refresh_owner_cursor(owner_metadata)
    return packed


def _read_contract_collections(payload: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    decisions = payload.get("decisions")
    prompt_summary = payload.get("prompt_summary")
    for owner in (decisions, prompt_summary):
        if not isinstance(owner, dict):
            continue
        raw_contract = cast(dict[str, Any], owner).get(_READ_CONTRACT_KEY)
        if not isinstance(raw_contract, dict):
            continue
        raw_collections = cast(dict[str, Any], raw_contract).get("collections")
        if isinstance(raw_collections, dict):
            return cast(dict[str, Any], raw_collections)
    return fallback


def _projection_snapshot_payload(row: GraphProjectionSnapshotModel) -> dict[str, Any]:
    return {
        "node_states": row.node_states,
        "task_states": row.task_states,
        "leases": row.leases,
        "ready_nodes": row.ready_nodes,
        "scheduler": row.scheduler,
        "lease_view": row.lease_view,
        "decisions": row.decisions,
    }


def _pack_projection_snapshot_row(row: GraphProjectionSnapshotModel) -> None:
    raw_contract = row.decisions.get(_READ_CONTRACT_KEY)
    if not isinstance(raw_contract, dict):
        return
    collections = cast(dict[str, Any], raw_contract).get("collections")
    if not isinstance(collections, dict):
        return
    packed = _pack_whole_owner_payload(
        _projection_snapshot_payload(row),
        cast(dict[str, Any], collections),
        _pydantic_pack_targets(_ProjectionOwnerReadModel),
    )
    for field in ("node_states", "task_states", "leases", "ready_nodes"):
        setattr(row, field, packed[field])
    row.scheduler = cast(dict[str, Any], packed["scheduler"])
    row.lease_view = cast(dict[str, Any], packed["lease_view"])
    row.decisions = cast(dict[str, Any], packed["decisions"])


def _node_detail_payload(row: GraphNodeDetailSummaryModel) -> dict[str, Any]:
    return {
        "input_ports": row.input_ports,
        "output_records": row.output_records,
        "file_state_records": row.file_state_records,
        "leases": row.leases,
        "active_lease": row.active_lease,
        "callback_history": row.callback_history,
        "events": row.events,
        "prompt_summary": row.prompt_summary,
    }


def pack_node_detail_row(row: GraphNodeDetailSummaryModel) -> None:
    prompt_summary = row.prompt_summary
    if not isinstance(prompt_summary, dict):
        return
    raw_contract = prompt_summary.get(_READ_CONTRACT_KEY)
    if not isinstance(raw_contract, dict):
        return
    collections = cast(dict[str, Any], raw_contract).get("collections")
    if not isinstance(collections, dict):
        return
    packed = _pack_whole_owner_payload(
        _node_detail_payload(row),
        cast(dict[str, Any], collections),
        _pydantic_pack_targets(_NodeDetailOwnerReadModel),
    )
    row.input_ports = cast(dict[str, Any], packed["input_ports"])
    row.output_records = cast(list[dict[str, Any]], packed["output_records"])
    row.file_state_records = cast(list[dict[str, Any]], packed["file_state_records"])
    row.leases = cast(list[dict[str, Any]], packed["leases"])
    row.active_lease = cast(dict[str, Any] | None, packed["active_lease"])
    row.callback_history = cast(list[dict[str, Any]], packed["callback_history"])
    row.events = cast(list[dict[str, Any]], packed["events"])
    row.prompt_summary = cast(dict[str, Any], packed["prompt_summary"])


_pack_node_detail_row = pack_node_detail_row


def bound_node_detail_owner(
    value: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Serialize one node-detail owner from the canonical Pydantic annotations."""
    bounded, metadata = _bounded_pydantic_owner_for_storage(
        value,
        _NodeDetailOwnerReadModel,
        "node_detail",
    )
    prompt_storage = cast(dict[str, Any], bounded["prompt_summary"])
    prompt_storage[_READ_CONTRACT_KEY] = {
        "revision": GRAPH_READ_CONTRACT_REVISION,
        "collections": metadata,
    }
    packed = _pack_whole_owner_payload(
        bounded,
        metadata,
        _pydantic_pack_targets(_NodeDetailOwnerReadModel),
    )
    packed_prompt = cast(dict[str, Any], packed["prompt_summary"])
    raw_contract = packed_prompt.pop(_READ_CONTRACT_KEY)
    packed_metadata = cast(dict[str, Any], raw_contract)["collections"]
    if not packed_prompt:
        packed["prompt_summary"] = None
    return packed, cast(dict[str, Any], packed_metadata)


def graph_aggregate_id(run_id: str) -> str:
    """events_v2 aggregate key for a run's graph event stream.

    Legacy workflow events use ``aggregate_id == run_id``; graph events are
    namespaced so the two streams never contend for the same
    (aggregate_id, version) sequence and never appear in each other's reads.
    """
    return f"{GRAPH_AGGREGATE_PREFIX}{run_id}"


def _iterables_equal(left: Any, right: Any) -> bool:
    """Compare two deterministic view iterators without retaining either view."""
    sentinel = object()
    left_iterator = iter(left)
    right_iterator = iter(right)
    while True:
        left_value = next(left_iterator, sentinel)
        right_value = next(right_iterator, sentinel)
        if left_value is sentinel or right_value is sentinel:
            return left_value is right_value
        if left_value != right_value:
            return False


def archival_views_are_semantically_unchanged(
    previous: GraphProjection,
    current: GraphProjection,
) -> bool:
    """Return whether all coupled archival rows would remain byte-equivalent.

    This is deliberately projection-semantic rather than event-name based.  A
    new canonical event type therefore gets the right archival behavior from
    what its reducer changes, without extending a fragile neutral allowlist.
    The iterators are compared row-by-row so the append path does not retain a
    second complete topology or blocker collection.
    """
    if not _iterables_equal(
        iter_archival_graph_topology_entries(
            previous,
            collection_limit=GRAPH_JSON_ARRAY_ITEMS,
        ),
        iter_archival_graph_topology_entries(
            current,
            collection_limit=GRAPH_JSON_ARRAY_ITEMS,
        ),
    ):
        return False
    if not _iterables_equal(
        iter_archival_final_invariant_blockers(
            [],
            previous,
            collection_limit=GRAPH_JSON_ARRAY_ITEMS,
        ),
        iter_archival_final_invariant_blockers(
            [],
            current,
            collection_limit=GRAPH_JSON_ARRAY_ITEMS,
        ),
    ):
        return False
    return task_states_view(previous) == task_states_view(
        current
    ) and task_region_snapshot_authority_view(previous) == task_region_snapshot_authority_view(
        current
    )


def _payload_with_durable_graph_position(
    event: EventEnvelope,
    position: int,
    run_id: str,
) -> dict[str, Any]:
    payload = dict(event.payload)
    if event.event_type in {"output_record_accepted", "file_state_accepted"}:
        _add_durable_record_base_fields(event, payload, position, run_id)
        _validate_durable_record_base_fields(event.event_type, payload)
    if event.event_type != "input_bound":
        return payload
    bound_at_position = payload.get("bound_at_position")
    if (
        isinstance(bound_at_position, int)
        and not isinstance(bound_at_position, bool)
        and bound_at_position > 0
    ):
        return payload
    payload["bound_at_position"] = position
    return payload


_RECORD_PAYLOAD_BASE_FIELDS = {
    "created_at",
    "graph_position",
    "payload",
    "producer_node_id",
    "producer_port",
    "provenance",
    "record_id",
    "record_type",
    "run_id",
    "schema_version",
}

_LEGACY_RECORD_METADATA_FIELDS = {"port", "record_kind", "schema"}


def _add_durable_record_base_fields(
    event: EventEnvelope,
    payload: dict[str, Any],
    position: int,
    run_id: str,
) -> None:
    port = payload.get("port")
    if event.event_type == "file_state_accepted" and not isinstance(port, str):
        port = "file_state"
        payload["port"] = port
    if isinstance(port, str) and port:
        payload.setdefault("producer_port", port)
        payload.setdefault("record_type", _record_type_for_port(port, payload))
    payload.setdefault("schema_version", 1)
    payload["run_id"] = run_id
    payload["created_at"] = event.timestamp.isoformat()
    payload["graph_position"] = position
    payload.setdefault("payload", _typed_record_payload(payload))


def _validate_durable_record_base_fields(event_type: str, payload: dict[str, Any]) -> None:
    for field in (
        "record_id",
        "record_type",
        "producer_node_id",
        "producer_port",
        "created_at",
        "graph_position",
        "run_id",
        "payload",
    ):
        value = payload.get(field)
        if value is None or value == "":
            msg = f"{event_type} missing durable record base field: {field}"
            raise ValueError(msg)
    schema_version = payload.get("schema_version")
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version <= 0
    ):
        msg = f"{event_type} has invalid durable record schema_version"
        raise ValueError(msg)
    port = payload.get("port")
    producer_port = payload.get("producer_port")
    if isinstance(port, str) and producer_port != port:
        msg = f"{event_type} producer_port does not match port"
        raise ValueError(msg)
    if not isinstance(payload.get("payload"), dict):
        msg = f"{event_type} payload base field must be an object"
        raise ValueError(msg)


def _record_type_for_port(port: str, payload: dict[str, Any]) -> str:
    if payload.get("record_kind") == "verification":
        return "verification_report"
    if payload.get("record_kind") == "file_state":
        return "file_state"
    if port in {"file_state", "accepted_file_state"}:
        return "file_state"
    return port


def _typed_record_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("record_type") == "file_state":
        # A file-state record keeps its body at the top level, candidate
        # inspection included. Copying that body here doubled every file-state
        # event, so an ordinary few-file change outgrew the envelope limit
        # (tier B, 2026-12-02). The descriptor names the owner instead.
        body = {
            key: value
            for key, value in payload.items()
            if key not in _RECORD_PAYLOAD_BASE_FIELDS and key not in _LEGACY_RECORD_METADATA_FIELDS
        }
        canonical_body = _canonical_json_bytes(body)
        return {
            "file_state_value_owner": "event.payload",
            "canonical_value_sha256": f"sha256:{sha256(canonical_body).hexdigest()}",
            "canonical_value_size_bytes": len(canonical_body),
        }
    value = payload.get("value")
    if isinstance(value, dict):
        if payload.get("record_type") == "semantic_artifact":
            canonical_value = _canonical_json_bytes(value)
            return {
                "semantic_artifact_value_owner": "event.payload.value",
                "canonical_value_sha256": f"sha256:{sha256(canonical_value).hexdigest()}",
                "canonical_value_size_bytes": len(canonical_value),
            }
        return dict(cast(dict[str, Any], value))
    return {
        key: value
        for key, value in payload.items()
        if key not in _RECORD_PAYLOAD_BASE_FIELDS and key not in _LEGACY_RECORD_METADATA_FIELDS
    }


def _is_verification_report_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "verification_report"
        or payload.get("record_kind") == "verification"
        or payload.get("port") == "verification_report"
        or payload.get("schema") == "VerificationReport"
    )


@dataclass(frozen=True)
class GraphEventSummary:
    event_id: str
    event_type: str
    run_id: str
    position: int
    timestamp: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class BoundedFullGraphEvent:
    """One public full-event row whose payload was selected under a byte cap.

    Event envelopes are stored as a single JSON value.  Request handlers must
    not deserialize an arbitrarily large envelope merely to then replace its
    payload with a bounded rendering.  Rows above ``payload_byte_cap`` retain
    their stable envelope identity and exact payload length, but deliberately
    omit the body.
    """

    event_id: str
    event_type: str
    run_id: str
    position: int
    timestamp: str
    payload_json: str | None
    payload_original_bytes: int


@dataclass(frozen=True)
class BoundedGraphHealth:
    """Compact, bounded facts for the graph-health endpoint.

    This deliberately does not attempt to reconstruct the full projection.
    ``summaries_complete`` is a proof about the disposable event-summary
    stream, not about the richer projection and node-detail read models.
    """

    event_count: int
    summaries_complete: bool
    run_state: str | None
    failed_nodes: tuple[dict[str, Any], ...]
    failed_nodes_total: int | None
    failed_nodes_truncated: bool
    patches_accepted: int | None
    patches_rejected: int | None
    patch_decisions: tuple[dict[str, Any], ...]
    patch_decisions_total: int | None
    patch_decisions_truncated: bool
    verifier_passed: int | None
    verifier_failed: int | None
    verifier_results: tuple[dict[str, Any], ...]
    verifier_results_total: int | None
    verifier_results_truncated: bool


@dataclass(frozen=True)
class FileStateReportPage:
    """One boundary-cursor page plus bounded facts owned by those boundaries."""

    boundaries: tuple[EventEnvelope, ...]
    has_more: bool
    associated_facts: tuple[EventEnvelope, ...]
    associated_fact_counts: dict[str, int]
    orphan_gatekeeper_fact_count: int


@dataclass(frozen=True)
class GraphPatchAttemptPage:
    """A bounded page of patch identities and all selected identity-owned facts.

    The primary query chooses one canonical position per patch ID.  The second
    query deliberately fetches facts for those IDs rather than an event window,
    so an outcome cannot spill into the next page.
    """

    proposals: tuple[dict[str, Any], ...]
    facts_by_patch_id: dict[str, tuple[dict[str, Any], ...]]
    creation_counts_by_patch_id: dict[str, tuple[int, int]]
    has_more: bool
    orphan_fact_count: int
    capped_fact_count: int
    partial: bool


def _empty_any_dict() -> dict[str, Any]:
    return {}


@dataclass(frozen=True)
class GraphNodeDetailSummary:
    run_id: str
    node_id: str
    position: int
    kind: str | None
    role: str | None
    state: str | None
    task_region_id: str | None
    input_ports: dict[str, list[str]]
    output_records: list[dict[str, Any]]
    file_state_records: list[dict[str, Any]]
    leases: list[dict[str, Any]]
    active_lease: dict[str, Any] | None
    callback_history: list[dict[str, Any]]
    events: list[dict[str, Any]]
    prompt_summary: dict[str, Any] | None = None
    read_contract: dict[str, Any] | None = None
    snapshot_authority: dict[str, Any] | None = None
    semantic_contract: dict[str, Any] = dataclass_field(default_factory=_empty_any_dict)
    readiness_reason: str | None = None
    usage_summary: dict[str, Any] = dataclass_field(default_factory=_empty_any_dict)


@dataclass(frozen=True)
class GraphProjectionCheckpoint:
    run_id: str
    position: int
    projection: GraphProjection
    schema_version: int
    terminal: bool


@dataclass(frozen=True)
class BoundedNodeEvidence:
    """Small, node-owned event windows for the evidence digest.

    ``truncated_node_ids`` means the digest deliberately did not inspect all
    evidence events for that node.  Callers must not describe those summaries
    as complete.
    """

    events_by_node: dict[str, tuple[EventEnvelope, ...]]
    lease_ids_by_node: dict[str, frozenset[str]]
    truncated_node_ids: frozenset[str]


@dataclass(frozen=True)
class EvidenceDigestNodeSummary:
    node_id: str
    state: str | None
    role: str | None
    deferred_reason: str | None


@dataclass(frozen=True)
class EvidenceDigestReadModel:
    """Fixed-size digest facts derived from compact, indexed read models."""

    node_summaries: tuple[EvidenceDigestNodeSummary, ...]
    ready_count: int
    blocked_count: int
    waiting_resource_count: int
    waiting_gate_count: int
    active_lease_count: int
    suspended_lease_count: int
    blockers: tuple[str, ...]


class GraphEventStore:
    """Append-only graph event store backed by ``events_v2``.

    ``events_v2.version`` is the run-local graph event position. Empty streams
    are considered to be at position ``0``; the first event is stored at
    position/version ``1``.

    Direct appends bypass graph-runtime outbox enforcement. Production command
    handling must use ``GraphController`` so side-effect-bearing events and
    their outbox rows commit atomically. This store is for read/replay and the
    controller's transaction boundary.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        journal_max_bytes: int = 64 * 1024 * 1024,
        maintained_read_model_writer: MaintainedReadModelWriter | None = None,
    ) -> None:
        self._session = session
        self._journal_max_bytes = journal_max_bytes
        if maintained_read_model_writer is None:
            from orchestrator.graph_runtime.maintained_writers import (
                GraphMaintainedReadModelWriter,
            )

            maintained_read_model_writer = GraphMaintainedReadModelWriter(session)
        self._maintained_read_model_writer = maintained_read_model_writer

    async def reliable_plan_rejection_count(self, run_id: str, node_id: str) -> int:
        """Count durable rejected patch calls for one planner node."""

        proposed_by = func.json_extract(EventV2Model.payload, "$.payload.proposed_by_node_id")
        command_type = func.json_extract(EventV2Model.payload, "$.payload.command_type")
        result = await self._session.scalar(
            select(func.count(EventV2Model.position))
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type.in_(("command_rejected", "graph_patch_rejected")))
            .where(proposed_by == node_id)
            .where(
                or_(
                    EventV2Model.event_type == "graph_patch_rejected",
                    command_type == "submit_patch",
                )
            )
        )
        return int(result or 0)

    async def run_effort_accounting(self, run_id: str) -> RunEffortAccounting:
        """Read durable run-wide effort facts without replaying the event stream.

        Counts are aggregated by SQLite from canonical event payloads. Missing
        typed evidence remains an explicit unknown bucket; absent run-wide
        policy is represented as an unset allowance rather than a guessed cap.
        """
        aggregate_id = graph_aggregate_id(run_id)
        rejection_category = func.json_extract(
            EventV2Model.payload, "$.payload.rejection_evidence.category"
        )
        grouped_event_rows = (
            await self._session.execute(
                select(
                    EventV2Model.event_type,
                    rejection_category,
                    func.count(EventV2Model.version),
                )
                .where(EventV2Model.aggregate_id == aggregate_id)
                .where(
                    EventV2Model.event_type.in_(
                        (
                            "runner_baseline_recorded",
                            "runner_recovery_requested",
                            "decision_answer_rejected",
                            "node_usage_recorded",
                            "clarification_requested",
                        )
                    )
                )
                .group_by(EventV2Model.event_type, rejection_category)
            )
        ).all()
        event_counts: dict[str, int] = {}
        categories: dict[str | None, int] = {}
        for event_type, category, count in grouped_event_rows:
            event_counts[str(event_type)] = event_counts.get(str(event_type), 0) + int(count)
            if event_type == "decision_answer_rejected":
                categories[category] = int(count)

        run_model = await self._session.get(RunModel, run_id)
        usage_read_model_available = run_model is not None
        run_usage = [
            ModelTokenUsage.model_validate(item)
            for item in (run_model.token_usage_by_model or [] if run_model is not None else [])
            if isinstance(item.get("graph_usage_key"), str)
        ]
        usage_event_count = len(run_usage)
        usage_execution_count = len(
            {
                str(item.graph_usage_key).rsplit(":", maxsplit=1)[0]
                for item in run_usage
                if item.graph_usage_key is not None
            }
        )
        total_reported_tokens = sum(
            item.gen_ai_usage_input_tokens + item.gen_ai_usage_output_tokens for item in run_usage
        )
        unpriced_usage_event_count = sum(item.rate_missing for item in run_usage)
        reported_cost_usd = sum(item.cost_usd for item in run_usage if not item.rate_missing)

        repeated_category = func.json_extract(
            EventV2Model.payload, "$.payload.rejection_evidence.category"
        )
        repeated_command = func.json_extract(
            EventV2Model.payload, "$.payload.rejection_evidence.command_sha256"
        )
        repeated_tests = func.json_extract(
            EventV2Model.payload, "$.payload.rejection_evidence.failed_test_ids"
        )
        repeated_rows = (
            await self._session.execute(
                select(
                    repeated_category,
                    repeated_command,
                    repeated_tests,
                    func.count(EventV2Model.version),
                )
                .where(EventV2Model.aggregate_id == aggregate_id)
                .where(EventV2Model.event_type == "decision_answer_rejected")
                .where(repeated_category == "candidate_check_failed")
                .where(repeated_command.is_not(None))
                .where(func.json_array_length(repeated_tests) > 0)
                .group_by(repeated_category, repeated_command, repeated_tests)
                .having(func.count(EventV2Model.version) > 1)
            )
        ).all()

        clarification_count = event_counts.get("clarification_requested", 0)
        runner_execution_count = event_counts.get("runner_baseline_recorded", 0)
        run_allowance_configured = False
        remaining_run_allowance: int | None = None
        runner_start_limit: int | None = None
        budget: GraphExecutionBudget | None = None
        remaining_rejected_answer_allowance: int | None = None
        budget_exhausted_reason: str | None = None
        if run_model is not None and "graph_execution_budget" in run_model.config:
            run_allowance_configured = True
            try:
                budget = GraphExecutionBudget.model_validate(
                    run_model.config["graph_execution_budget"]
                )
            except ValidationError:
                # Invalid persisted policy never authorizes a guess at unused
                # allowance. The driver rejects this configuration pre-start.
                remaining_run_allowance = None
            else:
                runner_start_limit = budget.max_runner_starts
                remaining_run_allowance = max(0, budget.max_runner_starts - runner_execution_count)
                if budget.max_rejected_answers is not None:
                    remaining_rejected_answer_allowance = max(
                        0,
                        budget.max_rejected_answers
                        - event_counts.get("decision_answer_rejected", 0),
                    )
                budget_exhausted_reason = await read_budget_exhausted_reason(self._session, run_id)
        repeated_failures = tuple(
            RepeatedRunFailure(
                category=str(category),
                command_sha256=str(command_hash),
                failed_test_ids=tuple(json.loads(str(test_ids))),
                count=int(count),
                disposition="repeated_failure_observed_no_run_policy",
            )
            for category, command_hash, test_ids, count in repeated_rows
        )
        return RunEffortAccounting(
            run_id=run_id,
            runner_execution_count=runner_execution_count,
            recovery_request_count=event_counts.get("runner_recovery_requested", 0),
            decision_rejection_count=event_counts.get("decision_answer_rejected", 0),
            semantic_correction_rejection_count=categories.get("candidate_check_failed", 0),
            environment_blockage_rejection_count=categories.get(
                "validation_environment_blocked", 0
            ),
            format_rejection_count=categories.get("submission_format_rejected", 0),
            rejection_category_unknown_count=max(
                0,
                event_counts.get("decision_answer_rejected", 0)
                - categories.get("candidate_check_failed", 0)
                - categories.get("validation_environment_blocked", 0)
                - categories.get("submission_format_rejected", 0),
            ),
            clarification_request_count=int(clarification_count or 0),
            usage_read_model_available=usage_read_model_available,
            usage_event_count=usage_event_count,
            usage_execution_count=usage_execution_count,
            runner_executions_without_usage_fact=max(
                0, runner_execution_count - usage_execution_count
            ),
            total_reported_tokens=total_reported_tokens,
            priced_usage_event_count=usage_event_count - unpriced_usage_event_count,
            unpriced_usage_event_count=unpriced_usage_event_count,
            reported_cost_usd=float(reported_cost_usd),
            repeated_failures=repeated_failures,
            run_allowance_configured=run_allowance_configured,
            remaining_run_allowance=remaining_run_allowance,
            runner_start_limit=runner_start_limit,
            execution_budget=budget,
            remaining_rejected_answer_allowance=remaining_rejected_answer_allowance,
            budget_exhausted_reason=budget_exhausted_reason,
        )

    async def append_events(
        self,
        run_id: str,
        expected_position: int,
        events: list[EventEnvelope],
        *,
        authoritative_projection: GraphProjection | None = None,
        head_position: int | None = None,
    ) -> list[EventEnvelope]:
        """Append events if the run stream is still at ``expected_position``.

        ``authoritative_projection`` is the immutable projection already loaded
        by ``GraphController`` before planning a command.  The controller passes
        it only after re-checking the exact stream head inside its write
        transaction.  Direct store callers omit it and retain the independent
        authoritative-prefix load.  ``head_position`` is the stream head that the
        caller read after it took the write lock in this same transaction.
        """
        if not events:
            return []

        current_position = (
            await self.current_position(run_id) if head_position is None else head_position
        )
        if current_position < expected_position:
            msg = (
                f"stale graph projection for run {run_id}: "
                f"expected {expected_position}, found {current_position}"
            )
            raise StaleProjectionError(msg)

        stored_events: list[EventEnvelope] = []
        rows: list[dict[str, Any]] = []
        for offset, event in enumerate(events, start=1):
            position = expected_position + offset
            stored = event.model_copy(
                update={
                    "run_id": run_id,
                    "position": position,
                    "payload": _payload_with_durable_graph_position(event, position, run_id),
                }
            )
            encoded = stored.model_dump_json().encode("utf-8")
            if len(encoded) > MAX_EVENT_ENVELOPE_BYTES:
                raise GraphEventEnvelopeTooLargeError(
                    event_type=stored.event_type,
                    observed_bytes=len(encoded),
                    limit_bytes=MAX_EVENT_ENVELOPE_BYTES,
                )
            stored_events.append(stored)
            rows.append(
                {
                    "aggregate_id": graph_aggregate_id(run_id),
                    "version": position,
                    "event_type": stored.event_type,
                    "payload": encoded.decode("utf-8"),
                    "timestamp": stored.timestamp.isoformat(),
                }
            )

        # Validate relationships against the authoritative prefix before any
        # event row is staged.  The checkpoint remains a disposable cache, so
        # this reducer pass is the acceptance boundary for relationships.
        if authoritative_projection is None:
            projection, position = await self._projection_for_append(run_id, current_position)
        else:
            projection = authoritative_projection
            position = current_position
        if position != expected_position:
            raise StaleProjectionError(
                f"stale graph projection for run {run_id}: "
                f"expected {expected_position}, found {position}"
            )
        previous_projection = projection
        for event in stored_events:
            projection = reduce_event(
                projection,
                _projection_event(event),
                enforce_relationships=True,
            )

        # One statement for the batch. A flush sends one INSERT per event.
        try:
            inserted = await self._session.execute(
                insert(EventV2Model).returning(EventV2Model.version, EventV2Model.position), rows
            )
        except IntegrityError as exc:
            await self._session.rollback()
            msg = f"stale graph projection for run {run_id}"
            raise StaleProjectionError(msg) from exc
        row_positions = {version: position for version, position in inserted.tuples()}
        journal_path = resolve_default_journal_path_from_session(self._session)
        if journal_path is not None:
            queue_event_outbox(
                self._session,
                JsonlOutboxObserver(journal_path, max_bytes=self._journal_max_bytes),
                [StoredEvent(position=row_positions[row["version"]], **row) for row in rows],
            )
        await self.append_event_summaries(run_id, stored_events)
        await self.append_artifact_references(run_id, stored_events)
        await self.append_node_detail_summaries(
            run_id,
            stored_events,
            expected_position=expected_position,
            projection=projection,
        )
        await self.advance_projection_snapshot(
            run_id,
            [_projection_event(event) for event in stored_events],
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )
        usage_events = [
            event for event in stored_events if event.event_type == "node_usage_recorded"
        ]
        if usage_events:
            await self.apply_run_usage_events(run_id, usage_events)
        return stored_events

    async def _projection_for_append(
        self,
        run_id: str,
        current_position: int,
    ) -> tuple[GraphProjection, int]:
        """Load the authoritative prefix without committing cache repairs."""
        if current_position == 0:
            return initial_projection(), 0

        checkpoint = await self.read_projection_checkpoint(run_id)
        if checkpoint is not None and checkpoint.position <= current_position:
            tail = await self._read_runtime_event_window(
                run_id,
                from_position=checkpoint.position + 1,
            )
            projection = checkpoint.projection
            for event in tail:
                projection = reduce_event(
                    projection,
                    _projection_event(event),
                    enforce_relationships=True,
                )
            position = max(checkpoint.position, _events_position(tail))
            if position == current_position:
                return projection, position

        events = await self._read_runtime_event_window(run_id, from_position=0)
        position = _events_position(events)
        if position != current_position:
            raise GraphReadModelUnavailable(
                run_id,
                "graph_projection_snapshot",
                "authoritative_prefix_unavailable",
                current_position=current_position,
            )
        return _projection_from_events(events), position

    async def read_run(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        """Read graph events for a run ordered by run-local position."""
        stmt = (
            select(EventV2Model)
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.version >= from_position)
            .order_by(EventV2Model.version)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        events: list[EventEnvelope] = []
        for row in result.scalars():
            payload = json.loads(row.payload)
            events.append(EventEnvelope.model_validate(payload))
        return events

    async def read_clarification_events(self, run_id: str) -> list[EventEnvelope]:
        """Read only clarification facts; unrelated graph history may be unavailable."""
        events: list[EventEnvelope] = []
        cursor = 0
        while True:
            rows = (
                await self._session.execute(
                    select(EventV2Model.version, EventV2Model.payload)
                    .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                    .where(EventV2Model.version > cursor)
                    .where(
                        EventV2Model.event_type.in_(
                            ("node_created", "clarification_requested", "clarification_answered")
                        )
                    )
                    .order_by(EventV2Model.version)
                    .limit(100)
                )
            ).all()
            events.extend(EventEnvelope.model_validate(json.loads(payload)) for _, payload in rows)
            if len(rows) < 100:
                return events
            cursor = int(rows[-1].version)

    async def read_bounded_full_event_page(
        self,
        run_id: str,
        *,
        from_position: int,
        limit: int,
        payload_byte_cap: int,
    ) -> list[BoundedFullGraphEvent]:
        """Read a page of full-event identities without decoding oversized bodies.

        The SQL ``CASE`` is important: a length probe alone would still select
        the raw event JSON into Python.  A body over the public payload cap is
        represented truthfully as unavailable/truncated instead of being
        decoded before the response budget can take effect.
        """
        if limit < 1:
            raise ValueError("limit must be positive")
        if payload_byte_cap < 1:
            raise ValueError("payload_byte_cap must be positive")
        await self.require_current_history_position(run_id, owner="events_full")
        effective_cap = min(payload_byte_cap, MAX_EVENT_ENVELOPE_BYTES)
        compacted_envelope = _compatibility_compacted_event_json()
        compacted_size = _json_utf8_byte_length(compacted_envelope)
        payload_json = func.json_extract(compacted_envelope, "$.payload")
        original_payload_size = _json_utf8_byte_length(
            func.json_extract(EventV2Model.payload, "$.payload")
        )
        result = await self._session.execute(
            select(
                EventV2Model.event_type,
                EventV2Model.version,
                EventV2Model.timestamp,
                func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
                original_payload_size.label("payload_size"),
                case(
                    (compacted_size <= effective_cap, payload_json),
                    else_=None,
                ).label("bounded_payload"),
            )
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.version >= from_position)
            .order_by(EventV2Model.version)
            .limit(limit)
        )
        return [
            BoundedFullGraphEvent(
                event_id=str(row.event_id or f"graph-event-{row.version}"),
                event_type=str(row.event_type),
                run_id=run_id,
                position=int(row.version),
                timestamp=str(row.timestamp),
                payload_json=(
                    str(row.bounded_payload) if row.bounded_payload is not None else None
                ),
                payload_original_bytes=int(row.payload_size or 0),
            )
            for row in result
        ]

    async def artifact_content_hash_is_referenced(
        self,
        content_hash: str,
        *,
        repo_name: str,
        excluding_run_id: str,
    ) -> bool:
        """Compatibility delegate to the session-owned artifact reader."""
        from orchestrator.graph_runtime.file_state_readers import (
            GraphArtifactReferenceReader,
        )

        return await GraphArtifactReferenceReader(
            self._session
        ).artifact_content_hash_is_referenced(
            content_hash,
            repo_name=repo_name,
            excluding_run_id=excluding_run_id,
        )

    async def append_artifact_references(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        """Compatibility delegate to the transaction-scoped maintained writer."""
        await self._maintained_read_model_writer.append_artifact_references(run_id, events)

    async def read_authorized_artifact_reference(
        self,
        run_id: str,
        content_hash: str,
    ) -> dict[str, Any] | None:
        """Compatibility delegate to the session-owned artifact reader."""
        from orchestrator.graph_runtime.file_state_readers import (
            GraphArtifactReferenceReader,
        )

        reference = await GraphArtifactReferenceReader(
            self._session
        ).read_authorized_artifact_reference(run_id, content_hash)
        return reference.as_dict() if reference is not None else None

    async def read_decision_answer_receipt_owner(
        self,
        run_id: str,
        content_hash: str,
    ) -> EventEnvelope | None:
        """Resolve the one semantic owner of a decision-answer receipt.

        The general artifact-reference index proves that bytes may be served;
        replay additionally needs the exact graph fact that assigned those
        bytes their accepted or rejected meaning.
        """
        rows = list(
            await self._session.scalars(
                select(EventV2Model)
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                .where(
                    EventV2Model.event_type.in_(
                        ("runner_submission_staged", "decision_answer_rejected")
                    )
                )
                .where(
                    func.json_extract(
                        EventV2Model.payload,
                        "$.payload.decision_answer_receipt_ref.content_hash",
                    )
                    == content_hash
                )
                .order_by(EventV2Model.version)
                .limit(2)
            )
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("decision answer receipt has multiple durable owner events")
        return EventEnvelope.model_validate_json(rows[0].payload)

    async def require_current_history_position(self, run_id: str, *, owner: str) -> int:
        """Check scalar authority integrity without request-time history replay."""
        from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader

        return await GraphHealthEvidenceReader(self._session).require_current_history_position(
            run_id, owner=owner
        )

    async def read_bounded_graph_health(
        self,
        run_id: str,
        detail_limit: int = 20,
    ) -> BoundedGraphHealth:
        """Compatibility delegate to the session-owned bounded health reader."""
        from orchestrator.graph_runtime.health_evidence_readers import (
            GraphHealthEvidenceReader,
        )

        return await GraphHealthEvidenceReader(self._session).read_bounded_graph_health(
            run_id,
            detail_limit=detail_limit,
        )

    async def read_graph_patch_attempt_page(
        self,
        run_id: str,
        *,
        after_position: int,
        limit: int,
    ) -> GraphPatchAttemptPage:
        """Compatibility delegate to the session-owned archival reader."""
        from orchestrator.graph_runtime.archival_readers import GraphArchivalReader

        return await GraphArchivalReader(self._session).read_graph_patch_attempt_page(
            run_id,
            after_position=after_position,
            limit=limit,
        )

    async def read_bounded_node_evidence(
        self,
        run_id: str,
        node_ids: tuple[str, ...],
        *,
        per_node_cap: int = MAX_EVIDENCE_DIGEST_EVENTS_PER_NODE,
    ) -> BoundedNodeEvidence:
        """Compatibility delegate to the session-owned evidence reader."""
        from orchestrator.graph_runtime.health_evidence_readers import (
            GraphHealthEvidenceReader,
        )

        return await GraphHealthEvidenceReader(self._session).read_bounded_node_evidence(
            run_id,
            node_ids,
            per_node_cap=per_node_cap,
        )

    async def read_evidence_digest_read_model(
        self,
        run_id: str,
        *,
        max_nodes: int,
    ) -> EvidenceDigestReadModel:
        """Compatibility delegate to the session-owned evidence reader."""
        from orchestrator.graph_runtime.health_evidence_readers import (
            GraphHealthEvidenceReader,
        )

        return await GraphHealthEvidenceReader(self._session).read_evidence_digest_read_model(
            run_id,
            max_nodes=max_nodes,
        )

    async def read_file_state_report_page(
        self,
        run_id: str,
        *,
        from_position: int,
        limit: int,
        path_limit: int,
    ) -> FileStateReportPage:
        """Compatibility delegate to the session-owned file-state reader."""
        from orchestrator.graph_runtime.file_state_readers import GraphFileStateReader

        await self.require_current_history_position(run_id, owner="file_state")
        return await GraphFileStateReader(self._session).read_file_state_report_page(
            run_id,
            from_position=from_position,
            limit=limit,
            path_limit=path_limit,
        )

    async def read_run_positions(
        self,
        run_id: str,
        positions: list[int],
    ) -> list[EventEnvelope]:
        """Read bounded full graph events for exact run-local positions.

        Node-detail ``payload_mode=full`` is a public read path.  It may only
        hydrate bodies which passed the same UTF-8 byte contract as full event
        pages; an oversized retained position is a retryable unavailable read
        model, never an accidental full JSON decode.
        """
        unique_positions = sorted(
            {position for position in positions if position > 0 and not isinstance(position, bool)}
        )
        if not unique_positions:
            return []
        compacted_payload = _compatibility_compacted_event_json()
        payload_size = _json_utf8_byte_length(compacted_payload)
        result = await self._session.execute(
            select(
                EventV2Model.version,
                payload_size.label("payload_size"),
                case(
                    (payload_size <= MAX_EVENT_ENVELOPE_BYTES, compacted_payload),
                    else_=None,
                ).label("bounded_payload"),
            )
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.version.in_(unique_positions))
            .order_by(EventV2Model.version)
        )
        events: list[EventEnvelope] = []
        for row in result:
            if row.bounded_payload is None:
                raise GraphReadModelUnavailable(
                    run_id,
                    GRAPH_READ_CONTRACTS["node_detail"].owner_read_model_name,
                    "full_event_payload_exceeds_byte_cap",
                    current_position=int(row.version),
                )
            payload = json.loads(str(row.bounded_payload))
            events.append(EventEnvelope.model_validate(payload))
        return events

    async def read_run_light(self, run_id: str, from_position: int = 0) -> list[EventEnvelope]:
        """Read graph events with only projection/search payload fields.

        This avoids selecting and validating the full JSON payload column for
        callback/output/file-state bodies. Use ``read_run`` only when an API or
        runtime path explicitly needs complete payloads.
        """
        return await self._read_run_extracting_fields(
            run_id,
            from_position,
            LIGHT_GRAPH_PAYLOAD_FIELDS,
            "light",
        )

    async def read_run_summary_rebuild(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        """Read only fields needed to rebuild compact graph summaries and snapshots."""
        return await self._read_run_extracting_fields(
            run_id,
            from_position,
            SUMMARY_REBUILD_PAYLOAD_FIELDS,
            "summary",
            include_nested_value_fallbacks=False,
            limit=limit,
        )

    async def read_run_projection(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        """Read only fields needed for the compact ``/graph`` projection."""
        return await self._read_run_extracting_fields(
            run_id,
            from_position,
            GRAPH_PROJECTION_PAYLOAD_FIELDS,
            "projection",
            include_nested_value_fallbacks=False,
            limit=limit,
        )

    async def read_current_bounded_projection_history(
        self,
        run_id: str,
        *,
        contract_key: Literal["topology", "final_blockers", "regions"],
    ) -> list[EventEnvelope]:
        """Return a complete, explicitly bounded projection-history view.

        These legacy derived endpoints need history facts that are not owned by
        the compact projection snapshot.  A request must therefore never fold
        an arbitrary stream merely because it happens to be available.  Read a
        one-row sentinel beyond the published contract instead; a larger
        stream is truthfully unavailable until a dedicated durable view exists.
        """
        contract = GRAPH_READ_CONTRACTS[contract_key]
        cap = contract.budget.sql_row_cap
        events = await self.read_run_projection(run_id, limit=cap + 1)
        if len(events) > cap:
            raise GraphReadModelUnavailable(
                run_id,
                contract.owner_read_model_name,
                "history_exceeds_bounded_view_cap",
                current_position=events[-1].position,
            )
        return events

    async def read_run_node_detail(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        """Read fields needed for summary node detail without large payload bodies."""
        return await self._read_run_extracting_fields(
            run_id,
            from_position,
            NODE_DETAIL_PAYLOAD_FIELDS,
            "node_detail",
            limit=limit,
        )

    async def _read_run_extracting_fields(
        self,
        run_id: str,
        from_position: int,
        fields: tuple[str, ...],
        retention_mode: RetentionMode,
        *,
        include_nested_value_fallbacks: bool = True,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        result = await self._session.execute(
            _extracting_statement(fields),
            {
                "aggregate_id": graph_aggregate_id(run_id),
                "from_position": from_position,
                "row_limit": -1 if limit is None else limit,
            },
        )

        events: list[EventEnvelope] = []
        for row in result.mappings():
            event_type = str(row["event_type"])
            retained_fields = getattr(EVENT_PAYLOAD_SPECS[event_type], retention_mode)
            payload = {
                field: _json_extract_payload_value(field, row[f"__payload_{field}"])
                for field in retained_fields
                if row.get(f"__payload_{field}") is not None
                or (
                    row.get(f"__payload_type_{field}") == "null"
                    and (
                        EVENT_PAYLOAD_SPECS[event_type].model.model_fields[field].is_required()
                        or (
                            field == "payload"
                            and event_type
                            in {
                                "callback_accepted",
                                "callback_duplicate_returned",
                                "callback_rejected_conflict",
                                "callback_rejected_stale",
                            }
                        )
                    )
                )
            }
            if (
                include_nested_value_fallbacks
                and "status" in fields
                and "status" not in payload
                and row.get("__value_status")
            ):
                payload["status"] = _json_extract_value(row["__value_status"])
            if (
                include_nested_value_fallbacks
                and "classification" in fields
                and "classification" not in payload
                and row.get("__value_classification")
            ):
                payload["classification"] = _json_extract_value(row["__value_classification"])
            if _is_verification_report_payload(payload) and not (
                retention_mode == "projection" and isinstance(payload.get("value"), dict)
            ):
                value_payload: dict[str, Any] = {}
                value_outcome = row.get("__value_outcome")
                if value_outcome is not None:
                    value_payload["outcome"] = _json_extract_value(value_outcome)
                value_reason = row.get("__value_reason")
                if value_reason is not None:
                    value_payload["reason"] = _json_extract_value(value_reason)
                value_grades = row.get("__value_grades")
                if value_grades is not None:
                    value_payload["grades"] = _json_extract_value(value_grades)
                if value_payload:
                    payload["value"] = value_payload
            record_type = payload.get("record_type")
            if (
                retention_mode == "projection"
                and event_type == "output_record_accepted"
                and record_type == "decision_answer"
                and row.get("__decision_answer_schema_version") is not None
            ):
                # Match _projection_event's versioned-answer exception. Other
                # accepted records still discard the legacy envelope version.
                payload["schema_version"] = _json_extract_payload_value(
                    "schema_version", row["__decision_answer_schema_version"]
                )
            if (
                retention_mode == "projection"
                and event_type == "output_record_accepted"
                and record_type == "file_state"
                and row.get("__payload_git") is not None
            ):
                # Match _projection_event: generic audit and canonical file-state
                # events carry the same immutable Git identity. Dropping it only
                # during SQL reconstruction turns their duplicate into a conflict.
                payload["git"] = _json_extract_payload_value("git", row["__payload_git"])
            port = payload.get("port")
            if record_type in {
                "decision_record",
                "authority_decision",
                "decision_request",
                "authority_request_record",
            } or port in {
                "decision_record",
                "authority_decision",
                "decision_request",
                "authority_request_record",
            }:
                value_payload = {
                    field: _json_extract_value(row[f"__decision_value_{field}"])
                    for field in DECISION_RECORD_VALUE_FIELDS
                    if row.get(f"__decision_value_{field}") is not None
                }
                if value_payload:
                    payload["value"] = value_payload
            if event_type in {"output_record_accepted", "file_state_accepted"}:
                # These durable record-envelope fields are writer-assigned,
                # not supplied by the event's nested payload.  Projection
                # reduction needs them to preserve record identity and
                # topology record positions during a narrow rebuild.
                payload["graph_position"] = int(row["version"])
                payload["run_id"] = run_id
            events.append(
                EventEnvelope(
                    event_id=str(row.get("event_id") or f"graph-event-{row['version']}"),
                    run_id=run_id,
                    position=int(row["version"]),
                    event_type=event_type,
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    causation_id=(
                        str(row["causation_id"]) if row.get("causation_id") is not None else None
                    ),
                    correlation_id=(
                        str(row["correlation_id"])
                        if row.get("correlation_id") is not None
                        else None
                    ),
                    timestamp=datetime.fromisoformat(str(row["timestamp"])),
                    payload=payload,
                )
            )
        return events

    async def read_run_summaries(
        self,
        run_id: str,
        from_position: int = 0,
        limit: int | None = None,
    ) -> list[GraphEventSummary]:
        """Read compact graph event rows without materializing large payloads."""
        await self.ensure_event_summaries(run_id)
        stmt = (
            select(GraphEventSummaryModel)
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.position >= from_position)
            .order_by(GraphEventSummaryModel.position)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        summaries = [
            GraphEventSummary(
                event_id=row.event_id,
                event_type=row.event_type,
                run_id=row.run_id,
                position=row.position,
                timestamp=row.timestamp,
                payload=dict(row.payload),
            )
            for row in result.scalars()
        ]
        return summaries

    async def read_current_run_summary_page(
        self,
        run_id: str,
        *,
        from_position: int,
        limit: int,
    ) -> list[GraphEventSummary]:
        """Read a bounded current summary page without repairing it on demand.

        Public API consumers must not turn a missing or stale disposable summary
        into a request-time replay of the authoritative stream.  Explicit
        maintenance callers retain ``rebuild_read_models`` for that work.
        """
        current = await self.require_current_history_position(run_id, owner="events_summary")
        summary_state = (
            await self._session.execute(
                select(func.count(), func.max(GraphEventSummaryModel.position)).where(
                    GraphEventSummaryModel.run_id == run_id
                )
            )
        ).one()
        summary_count = int(summary_state[0] or 0)
        summary_position = int(summary_state[1] or 0)
        if summary_count != current or summary_position != current:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["events_summary"].owner_read_model_name,
                "missing_or_stale",
                current_position=current,
            )
        result = await self._session.execute(
            select(GraphEventSummaryModel)
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.position >= from_position)
            .order_by(GraphEventSummaryModel.position)
            .limit(limit)
        )
        return [
            GraphEventSummary(
                event_id=row.event_id,
                event_type=row.event_type,
                run_id=row.run_id,
                position=row.position,
                timestamp=row.timestamp,
                payload=dict(row.payload),
            )
            for row in result.scalars()
        ]

    async def read_current_node_detail_summary(
        self,
        run_id: str,
        node_id: str,
    ) -> GraphNodeDetailSummary | None:
        """Compatibility delegate to the session-owned bounded node reader."""
        from orchestrator.graph_runtime.node_detail_readers import GraphNodeDetailReader

        return await GraphNodeDetailReader(self._session).read_current_summary(run_id, node_id)

    async def read_current_projection_snapshot(
        self,
        run_id: str,
    ) -> GraphProjectionSnapshotModel | None:
        """Read a valid current projection snapshot without rebuilding history."""
        from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader

        current, snapshot = await GraphHealthEvidenceReader(self._session).read_current_owner(
            run_id, GraphProjectionSnapshotModel, owner="graph"
        )
        if current == 0:
            return None
        if snapshot is None or snapshot.position != current:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["graph"].owner_read_model_name,
                "missing_or_stale",
                current_position=current,
            )
        if not _projection_snapshot_revision_is_current(snapshot):
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["graph"].owner_read_model_name,
                "schema_mismatch",
                current_position=current,
            )
        return snapshot

    async def read_node_detail_summary(
        self,
        run_id: str,
        node_id: str,
    ) -> GraphNodeDetailSummary | None:
        """Read one compact node-detail summary, rebuilding if disposable rows are stale."""
        await self.ensure_node_detail_summaries(run_id)
        from orchestrator.graph_runtime.node_detail_readers import GraphNodeDetailReader

        reader = GraphNodeDetailReader(self._session)
        summary = await reader.read_summary(run_id, node_id)
        if summary is None and await self.current_position(run_id) > 0:
            await self.rebuild_node_detail_summaries(run_id)
            summary = await reader.read_summary(run_id, node_id)
        return summary

    async def read_projection_snapshot(
        self,
        run_id: str,
    ) -> GraphProjectionSnapshotModel | None:
        """Read the current materialized graph projection, rebuilding if stale."""
        await self.ensure_projection_snapshot(run_id)
        return await self._session.get(GraphProjectionSnapshotModel, run_id)

    async def read_projection_checkpoint(
        self,
        run_id: str,
    ) -> GraphProjectionCheckpoint | None:
        """Read a valid full-projection checkpoint without forcing a rebuild."""
        row = await self._session.get(GraphProjectionCheckpointModel, run_id)
        return await self._validate_projection_checkpoint_row(run_id, row)

    async def _validate_projection_checkpoint_row(
        self,
        run_id: str,
        row: GraphProjectionCheckpointModel | None,
    ) -> GraphProjectionCheckpoint | None:
        """Validate or invalidate a checkpoint row already read by this session."""
        if row is None:
            return None
        schema_version = row.projection_schema_version
        try:
            if not checkpoint_schema_is_current(schema_version):
                raise ValueError("projection checkpoint schema is not current")
            projection = _projection_from_checkpoint_row(row)
        except (
            ValidationError,
            ValueError,
            ProjectionCheckpointCodecError,
            ProjectionCheckpointIntegrityError,
        ):
            await self._session.execute(
                delete(GraphProjectionCheckpointModel).where(
                    GraphProjectionCheckpointModel.run_id == run_id
                )
            )
            await self._session.flush()
            return None
        return GraphProjectionCheckpoint(
            run_id=run_id,
            position=row.position,
            projection=projection,
            schema_version=schema_version,
            terminal=row.terminal,
        )

    async def _checkpoint_from_stored(
        self, run_id: str, stored: dict[str, Any] | None
    ) -> GraphProjectionCheckpoint | None:
        """Validate a checkpoint, unless this exact content has already passed."""
        if stored is None:
            return None
        cache = cast(DecodedRowCache | None, self._session.info.get(DecodedRowCache))
        known = cache.get(run_id, stored) if cache is not None else None
        if known is not None:
            return cast(GraphProjectionCheckpoint, known)
        # This row is only a value for validation. It never joins the session.
        checkpoint = await self._validate_projection_checkpoint_row(
            run_id,
            GraphProjectionCheckpointModel(
                **{**stored, "envelope": json.loads(stored["envelope"])}
            ),
        )
        if cache is not None and checkpoint is not None:
            cache.put(run_id, stored, checkpoint)
        return checkpoint

    async def read_current_projection_view(self, run_id: str) -> GraphProjectionCheckpoint | None:
        """Return the current durable projection for a public derived view.

        Unlike runtime recovery, a public read never repairs a missing snapshot
        by replaying authority history.  The caller gets a typed unavailable
        error and can retry after the writer/recovery maintenance advances the
        durable checkpoint.
        """
        from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader

        current, checkpoint_row = await GraphHealthEvidenceReader(self._session).read_current_owner(
            run_id, GraphProjectionCheckpointModel, owner="runtime_health"
        )
        if current == 0:
            return None
        checkpoint = (
            await self.read_projection_checkpoint(run_id) if checkpoint_row is not None else None
        )
        if checkpoint is None or checkpoint.position != current:
            raise GraphReadModelUnavailable(
                run_id,
                "graph_projection_snapshot",
                "missing_or_stale",
                current_position=current,
            )
        return checkpoint

    async def read_current_archival_view_page(
        self,
        run_id: str,
        view_name: Literal["topology", "final_blockers", "regions"],
        *,
        after_sequence: int,
        limit: int,
        expected_position: int | None = None,
    ) -> tuple[int, BoundedGraphPage[dict[str, Any]]] | None:
        """Compatibility delegate to the session-owned archival reader."""
        from orchestrator.graph_runtime.archival_readers import GraphArchivalReader

        return await GraphArchivalReader(self._session).read_current_archival_view_page(
            run_id,
            view_name,
            after_sequence=after_sequence,
            limit=limit,
            expected_position=expected_position,
        )

    async def load_projection_with_tail(
        self,
        run_id: str,
        *,
        persist_checkpoint: bool = True,
    ) -> tuple[GraphProjection, list[EventEnvelope], int]:
        """Load the latest valid snapshot and fold only events after it.

        If the checkpoint is missing, version-mismatched, or malformed, recover
        only from the fixed runtime replay window.  Runtime callers must never
        turn a corrupt disposable checkpoint into an unbounded database read:
        a larger recovery is an explicitly unavailable runtime read model.
        """
        from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader

        # ``populate_existing`` on the joined owner read would overwrite a
        # checkpoint already held by this session, including local nested JSON
        # edits that SQLAlchemy does not track as dirty. Preserve the original
        # session-owned path in that case.
        identity = self._session.identity_key(GraphProjectionCheckpointModel, run_id)
        existing_row = self._session.identity_map.get(identity)
        authority_position: int | None = None
        if existing_row is not None:
            await self.require_current_history_position(run_id, owner="graph_recovery")
            checkpoint = await self.read_projection_checkpoint(run_id)
        else:
            # Read the integrity proof and checkpoint row in the same SQLite
            # statement. The checkpoint can be used without a tail query only
            # when its position matches that statement's authority head; a
            # later writer is observed by the next read or rejected by the
            # controller's transactional head recheck.
            authority_position, stored = await GraphHealthEvidenceReader(
                self._session
            ).read_current_owner_as_stored(
                run_id, GraphProjectionCheckpointModel, owner="graph_recovery"
            )
            checkpoint = await self._checkpoint_from_stored(run_id, stored)
        if checkpoint is None:
            events = await self._read_runtime_event_window(run_id, from_position=0)
            projection = _projection_from_events(events)
            position = _events_position(events)
            if position > 0 and persist_checkpoint:
                await self.persist_projection_snapshot(run_id, projection, position)
                await self._session.commit()
            return projection, events, position

        if authority_position is not None and checkpoint.position == authority_position:
            return checkpoint.projection, [], authority_position

        tail = await self._read_runtime_event_window(run_id, from_position=checkpoint.position + 1)
        projection = checkpoint.projection
        for event in tail:
            projection = reduce_event(
                projection, _projection_event(event), enforce_relationships=True
            )
        position = max(checkpoint.position, _events_position(tail))
        if position != checkpoint.position and persist_checkpoint:
            await self.persist_projection_snapshot(run_id, projection, position)
            await self._session.commit()
        return projection, tail, position

    async def _read_runtime_event_window(
        self,
        run_id: str,
        *,
        from_position: int,
    ) -> list[EventEnvelope]:
        """Read the bounded recovery tail required by the runtime contract."""
        contract = GRAPH_READ_CONTRACTS["runtime"]
        cap = contract.budget.decode_cap
        events = await self._read_bounded_event_envelopes(
            run_id,
            from_position=from_position,
            limit=cap + 1,
            owner=contract.owner_read_model_name,
        )
        if len(events) > cap:
            raise GraphReadModelUnavailable(
                run_id,
                contract.owner_read_model_name,
                "recovery_tail_exceeds_bounded_cap",
                current_position=events[-1].position,
            )
        return events

    async def _read_bounded_event_envelopes(
        self,
        run_id: str,
        *,
        from_position: int,
        limit: int,
        owner: str,
    ) -> list[EventEnvelope]:
        """Decode a fixed event window only after SQL has enforced byte caps."""
        compacted_payload = _compatibility_compacted_event_json()
        payload_size = _json_utf8_byte_length(compacted_payload)
        result = await self._session.execute(
            select(
                EventV2Model.version,
                case(
                    (payload_size <= MAX_EVENT_ENVELOPE_BYTES, compacted_payload),
                    else_=None,
                ).label("bounded_payload"),
            )
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.version >= from_position)
            .order_by(EventV2Model.version)
            .limit(limit)
        )
        events: list[EventEnvelope] = []
        for row in result:
            if row.bounded_payload is None:
                raise GraphReadModelUnavailable(
                    run_id,
                    owner,
                    "event_payload_exceeds_byte_cap",
                    current_position=int(row.version),
                )
            try:
                events.append(EventEnvelope.model_validate(json.loads(str(row.bounded_payload))))
            except (json.JSONDecodeError, ValidationError) as exc:
                raise GraphReadModelUnavailable(
                    run_id,
                    owner,
                    "malformed_event_payload",
                    current_position=int(row.version),
                ) from exc
        return events

    async def read_bounded_runtime_events(
        self,
        run_id: str,
        *,
        from_position: int = 0,
    ) -> list[EventEnvelope]:
        """Read execution facts only when their required window is bounded.

        Runtime consumers must use this instead of ``read_run``.  A durable
        checkpoint owns current scheduling state; this small event window is
        reserved for the few execution facts that have not yet been promoted
        into that checkpoint.  If a caller needs more than the published
        window, it must pause/retry for a dedicated read model rather than
        silently replaying the authority log.
        """
        return await self._read_runtime_event_window(run_id, from_position=from_position)

    async def read_bounded_runtime_projection_facts(
        self,
        run_id: str,
    ) -> list[EventEnvelope] | None:
        """Return complete runtime diagnostics only when they fit the tail cap.

        The execution checkpoint remains authoritative for scheduling.  The
        optional history facts only improve diagnostic reasons, so a large run
        deliberately omits them instead of performing a full replay.
        """
        contract = GRAPH_READ_CONTRACTS["runtime"]
        cap = contract.budget.decode_cap
        try:
            events = await self._read_bounded_event_envelopes(
                run_id,
                from_position=0,
                limit=cap + 1,
                owner=contract.owner_read_model_name,
            )
        except GraphReadModelUnavailable:
            return None
        return events if len(events) <= cap else None

    async def ensure_read_models(self, run_id: str) -> None:
        """Rebuild disposable graph read models if missing or behind events_v2."""
        await self.ensure_event_summaries(run_id)
        await self.ensure_projection_snapshot(run_id)
        await self.ensure_node_detail_summaries(run_id)

    async def ensure_runtime_projection_checkpoint(self, run_id: str) -> None:
        """Ensure a current complete checkpoint through batched maintenance replay.

        This is the upgrade/recovery path for databases created before runtime
        checkpoints had a dedicated owner.  It is deliberately a maintenance
        operation rather than a request-time fallback: command handling stays
        bounded to checkpoint plus tail, while startup can rebuild any missing,
        corrupt, or stale disposable owner in fixed event batches.
        """
        current = await self.require_current_history_position(run_id, owner="graph_recovery")
        checkpoint = await self.read_projection_checkpoint(run_id)
        if current == 0:
            if checkpoint is not None:
                await self._session.execute(
                    delete(GraphProjectionCheckpointModel).where(
                        GraphProjectionCheckpointModel.run_id == run_id
                    )
                )
                await self._session.flush()
            return
        if checkpoint is not None and checkpoint.position == current:
            return
        await self.rebuild_read_models(run_id)

    async def ensure_event_summaries(self, run_id: str) -> None:
        """Rebuild compact event summaries if missing or behind events_v2."""
        current = await self.require_current_history_position(run_id, owner="graph_recovery")
        count = await self._session.scalar(
            select(func.count())
            .select_from(GraphEventSummaryModel)
            .where(GraphEventSummaryModel.run_id == run_id)
        )
        summary_count = int(count or 0)
        if current == 0:
            if summary_count:
                await self.delete_read_models(run_id)
            return
        if summary_count != current:
            await self.rebuild_read_models(run_id)

    async def ensure_projection_snapshot(self, run_id: str) -> None:
        """Rebuild current-state graph snapshot if missing or behind events_v2."""
        current = await self.require_current_history_position(run_id, owner="graph_recovery")
        snapshot = await self._session.get(GraphProjectionSnapshotModel, run_id)
        if current == 0:
            if snapshot is not None:
                await self.delete_read_models(run_id)
            return
        rebuild_required = (
            snapshot is None
            or snapshot.position != current
            or not _projection_snapshot_revision_is_current(snapshot)
        )
        if rebuild_required:
            await self.rebuild_read_models(run_id)

    async def ensure_node_detail_summaries(self, run_id: str) -> None:
        """Rebuild compact node-detail rows if missing or behind events_v2."""
        current = await self.require_current_history_position(run_id, owner="graph_recovery")
        checkpoint = await self._session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        if current == 0:
            if checkpoint is not None:
                await self.delete_node_detail_summaries(run_id)
            return
        if checkpoint is None or checkpoint.position != current:
            await self.rebuild_node_detail_summaries(run_id)

    async def append_event_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        """Compatibility delegate to the transaction-scoped maintained writer."""
        await self._maintained_read_model_writer.append_event_summaries(run_id, events)

    async def append_node_detail_summaries(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
    ) -> None:
        """Delegate node-detail maintenance to the caller-scoped writer."""
        await self._maintained_read_model_writer.append_node_detail_summaries(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
        )

    async def advance_projection_snapshot(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        expected_position: int,
        projection: GraphProjection | None = None,
        previous_projection: GraphProjection | None = None,
    ) -> None:
        """Delegate checkpoint and bounded snapshot maintenance to the writer."""
        await self._maintained_read_model_writer.advance_projection_snapshot(
            run_id,
            events,
            expected_position=expected_position,
            projection=projection,
            previous_projection=previous_projection,
        )

    async def persist_projection_snapshot(
        self,
        run_id: str,
        projection: GraphProjection,
        position: int,
        *,
        previous_position: int | None = None,
        archival_views_unchanged: bool = False,
    ) -> GraphProjectionSnapshotModel:
        """Compatibility delegate to the maintained checkpoint/snapshot owner."""
        return await self._maintained_read_model_writer.persist_projection_snapshot(
            run_id,
            projection,
            position,
            previous_position=previous_position,
            archival_views_unchanged=archival_views_unchanged,
        )

    async def rebuild_archival_views(
        self,
        run_id: str,
        *,
        batch_size: int = GRAPH_READ_MODEL_REBUILD_BATCH_EVENTS,
    ) -> bool:
        """Delegate archival generation maintenance to the scoped writer."""
        await self.require_current_history_position(run_id, owner="graph_recovery")
        return await self._maintained_read_model_writer.rebuild_archival_views(
            run_id,
            batch_size=batch_size,
        )

    async def advance_archival_view_maintenance(
        self,
        run_id: str,
        *,
        batch_size: int = GRAPH_READ_MODEL_REBUILD_BATCH_EVENTS,
    ) -> bool:
        """Compatibility name for the explicit generation rebuild."""
        return await self.rebuild_archival_views(run_id, batch_size=batch_size)

    async def commit_read_model_changes(self) -> None:
        """Persist disposable read-model rebuilds performed during API reads."""
        await self._session.commit()

    async def delete_read_models(self, run_id: str) -> None:
        """Delete disposable graph read models for a run."""
        await self._session.execute(
            delete(GraphEventSummaryModel).where(GraphEventSummaryModel.run_id == run_id)
        )
        await self._session.execute(
            delete(GraphProjectionSnapshotModel).where(
                GraphProjectionSnapshotModel.run_id == run_id
            )
        )
        await self._session.execute(
            delete(GraphProjectionCheckpointModel).where(
                GraphProjectionCheckpointModel.run_id == run_id
            )
        )
        await self._session.execute(
            delete(GraphTopologyViewEntryModel).where(GraphTopologyViewEntryModel.run_id == run_id)
        )
        await self._session.execute(
            delete(GraphFinalBlockerViewEntryModel).where(
                GraphFinalBlockerViewEntryModel.run_id == run_id
            )
        )
        await self._session.execute(
            delete(GraphRegionViewEntryModel).where(GraphRegionViewEntryModel.run_id == run_id)
        )
        await self._session.execute(
            delete(GraphArchivalViewCheckpointModel).where(
                GraphArchivalViewCheckpointModel.run_id == run_id
            )
        )
        await self.delete_node_detail_summaries(run_id, flush=False)
        await self._session.flush()

    async def delete_node_detail_summaries(self, run_id: str, *, flush: bool = True) -> None:
        """Delete disposable compact node-detail rows for a run."""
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
        if flush:
            await self._session.flush()

    async def rebuild_read_models(
        self,
        run_id: str,
        *,
        batch_size: int = GRAPH_READ_MODEL_REBUILD_BATCH_EVENTS,
    ) -> GraphProjectionSnapshotModel | None:
        """Rebuild disposable graph read owners in fixed-size keyset batches.

        Maintenance must not load an arbitrary run history into one Python
        list.  Each owner reads the next position window through its narrow
        extraction contract, advances the durable owner rows, and discards the
        batch before continuing.  ``from_position`` is a keyset cursor rather
        than an offset, so a caller can safely repeat this work after a
        transaction rollback without a growing scan.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be positive")

        await self.require_current_history_position(run_id, owner="graph_recovery")
        await self.delete_read_models(run_id)
        projection = initial_projection()
        from_position = 1
        position = 0
        await self.reset_run_usage_read_model(run_id)

        while True:
            projection_events = await self.read_run_projection(
                run_id, from_position=from_position, limit=batch_size
            )
            if not projection_events:
                break
            summary_events = await self.read_run_summary_rebuild(
                run_id, from_position=from_position, limit=batch_size
            )
            node_detail_events = await self.read_run_node_detail(
                run_id, from_position=from_position, limit=batch_size
            )

            # All narrow readers use the same keyset window.  Treat a partial
            # owner extraction as corruption rather than silently publishing
            # a checkpoint that skipped an authoritative position.
            batch_end = projection_events[-1].position
            if (
                not summary_events
                or not node_detail_events
                or summary_events[-1].position != batch_end
                or node_detail_events[-1].position != batch_end
            ):
                raise GraphReadModelUnavailable(
                    run_id,
                    "graph_read_model_rebuild",
                    "incomplete_keyset_batch",
                    current_position=batch_end,
                )

            await self.append_event_summaries(run_id, summary_events)
            await self.append_artifact_references(run_id, summary_events)
            for event in projection_events:
                projection = reduce_event(projection, event, enforce_relationships=True)
            await self.append_node_detail_summaries(
                run_id,
                node_detail_events,
                expected_position=position,
                projection=projection,
            )
            await self.apply_run_usage_events(run_id, summary_events)
            position = batch_end
            from_position = batch_end + 1

        if position == 0:
            return None
        snapshot = await self.persist_projection_snapshot(run_id, projection, position)
        return snapshot

    async def replace_run_usage_read_model(
        self,
        run_id: str,
        events: list[EventEnvelope],
    ) -> None:
        """Replace graph-run usage read fields from a caller-provided full replay."""
        await self.reset_run_usage_read_model(run_id)
        await self.apply_run_usage_events(run_id, events)

    async def reset_run_usage_read_model(self, run_id: str) -> None:
        """Delegate disposable usage reset to the caller-scoped writer."""
        await self._maintained_read_model_writer.reset_run_usage_read_model(run_id)

    async def apply_run_usage_events(
        self,
        run_id: str,
        events: list[EventEnvelope],
        *,
        run_model: RunModel | None = None,
    ) -> None:
        """Delegate graph usage maintenance to the caller-scoped writer."""
        await self._maintained_read_model_writer.append_run_usage_events(
            run_id,
            events,
            run_model=run_model,
        )

    async def rebuild_node_detail_summaries(self, run_id: str, *, batch_size: int = 100) -> None:
        """Rebuild node-detail owners by bounded, keyset event windows.

        Each window is applied through the same incremental writer used by live
        appends. Normalized facts retain exact totals while public summaries
        retain only capped prefixes and stable continuations; arbitrarily large
        collections do not promise whole-list byte counts or digests.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        await self.require_current_history_position(run_id, owner="graph_recovery")
        await self.delete_node_detail_summaries(run_id)
        projection_checkpoint = await self.read_projection_checkpoint(run_id)
        current_position = await self.current_position(run_id)
        if projection_checkpoint is None or projection_checkpoint.position != current_position:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["node_detail"].owner_read_model_name,
                "missing_or_stale_projection_checkpoint",
                current_position=current_position,
            )
        projection = projection_checkpoint.projection
        from_position = 1
        checkpoint_position = 0
        while True:
            events = await self.read_run_node_detail(
                run_id,
                from_position=from_position,
                limit=batch_size,
            )
            if not events:
                return
            await self.append_node_detail_summaries(
                run_id,
                events,
                expected_position=checkpoint_position,
                projection=projection,
            )
            checkpoint_position = events[-1].position
            from_position = checkpoint_position + 1
            if len(events) < batch_size:
                return

    async def read_run_summaries_from_events(
        self,
        run_id: str,
        from_position: int = 0,
    ) -> list[GraphEventSummary]:
        """Legacy replay summary path retained for parity tests and fallback analysis."""
        aggregate_id = graph_aggregate_id(run_id)
        normal_result = await self._session.execute(
            select(EventV2Model)
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.version >= from_position)
            .where(EventV2Model.event_type.not_in(HEAVY_GRAPH_EVENT_TYPES))
            .order_by(EventV2Model.version)
        )
        summaries = [
            _summary_from_event(EventEnvelope.model_validate(json.loads(row.payload)))
            for row in normal_result.scalars()
        ]

        heavy_selects = [
            func.json_extract(EventV2Model.payload, f"$.payload.{field}").label(field)
            for field in SUMMARY_PAYLOAD_FIELDS
        ]
        heavy_result = await self._session.execute(
            select(
                EventV2Model.event_type,
                EventV2Model.version,
                EventV2Model.timestamp,
                func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
                *heavy_selects,
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.version >= from_position)
            .where(EventV2Model.event_type.in_(HEAVY_GRAPH_EVENT_TYPES))
            .order_by(EventV2Model.version)
        )
        for row in heavy_result.mappings():
            payload = {
                field: row[field] for field in SUMMARY_PAYLOAD_FIELDS if row.get(field) is not None
            }
            _compact_summary_candidate_id(payload)
            event_id = row.get("event_id")
            summaries.append(
                GraphEventSummary(
                    event_id=str(event_id or f"graph-event-{row['version']}"),
                    event_type=str(row["event_type"]),
                    run_id=run_id,
                    position=int(row["version"]),
                    timestamp=str(row["timestamp"]),
                    payload=payload,
                )
            )
        return sorted(summaries, key=lambda event: event.position)

    async def current_position(self, run_id: str) -> int:
        result = await self._session.execute(
            select(func.max(EventV2Model.version)).where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id)
            )
        )
        return int(result.scalar_one_or_none() or 0)


def summarize_graph_event(event: EventEnvelope) -> GraphEventSummary:
    if event.event_type == "edge_created":
        edge_payload = _bounded_event_payload_for_storage(
            _summarize_edge_created_payload(event.payload)
        )
        return GraphEventSummary(
            event_id=event.event_id,
            event_type=event.event_type,
            run_id=event.run_id,
            position=event.position,
            timestamp=event.timestamp.isoformat(),
            payload=edge_payload,
        )
    payload = {
        key: value
        for key, value in event.payload.items()
        if key in SUMMARY_PAYLOAD_FIELDS
        or key
        in {
            "blockers",
            "graph_verifier_grades",
            "patch_ops",
            "patch_rejection_reasons",
            "tokens_by_node",
            "tokens_by_node_kind",
        }
    }
    ops = event.payload.get("ops") or event.payload.get("operations")
    if isinstance(ops, list):
        payload["patch_ops"] = len(cast(list[Any], ops))
    value = event.payload.get("value")
    if isinstance(value, dict):
        typed_value = cast(dict[str, Any], value)
        grades = typed_value.get("grades")
        if grades is not None:
            value_summary: dict[str, Any] = {"grades": grades}
            outcome = typed_value.get("outcome")
            if isinstance(outcome, str):
                value_summary["outcome"] = outcome
            payload["value"] = value_summary
    grades = event.payload.get("grades")
    if grades is not None:
        payload["grades"] = grades
    _compact_summary_candidate_id(payload)
    payload = _bounded_event_payload_for_storage(payload)
    return GraphEventSummary(
        event_id=event.event_id,
        event_type=event.event_type,
        run_id=event.run_id,
        position=event.position,
        timestamp=event.timestamp.isoformat(),
        payload=payload,
    )


def _compact_summary_candidate_id(payload: dict[str, Any]) -> None:
    """Replace oversized candidate identities with stable compact summary metadata."""
    candidate_id = payload.get("candidate_id")
    if not isinstance(candidate_id, str):
        return
    candidate_id_bytes = candidate_id.encode()
    if len(candidate_id_bytes) <= MAX_SUMMARY_CANDIDATE_ID_BYTES:
        return
    candidate_id_sha256 = sha256(candidate_id_bytes).hexdigest()
    payload["candidate_id"] = f"sha256:{candidate_id_sha256}"
    payload["candidate_id_hashed"] = True
    payload["candidate_id_original_chars"] = len(candidate_id)
    payload["candidate_id_original_bytes"] = len(candidate_id_bytes)
    payload["candidate_id_sha256"] = candidate_id_sha256


def _summarize_edge_created_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return only normalized, bounded edge identity facts for timelines."""
    nested = payload.get("edge")
    source = cast(dict[str, Any], nested) if isinstance(nested, dict) else payload
    summary: dict[str, Any] = {}
    partial = False
    for field in ("edge_id", "from_node_id", "to_node_id", "dependency_type", "patch_id"):
        value = source.get(field)
        if not isinstance(value, str):
            continue
        if len(value) <= MAX_SUMMARY_EDGE_STRING_CHARS:
            summary[field] = value
            continue
        partial = True
        summary[f"{field}_truncated"] = True
        summary[f"{field}_original_chars"] = len(value)
        summary[f"{field}_sha256"] = sha256(value.encode()).hexdigest()
    if partial:
        summary["summary_partial"] = True
    return summary


def _summary_from_event(event: EventEnvelope) -> GraphEventSummary:
    return summarize_graph_event(event)


def _projection_event(event: EventEnvelope) -> EventEnvelope:
    """Return the same retained event shape used by projection rebuilds.

    Appends arrive with the full authoritative payload, while rebuilds select
    only ``GRAPH_PROJECTION_PAYLOAD_FIELDS`` from SQLite.  Reducing different
    event shapes made a live compact checkpoint diverge from its bounded
    rebuild.  Keep projection state deliberately independent of discarded
    payload bodies in both paths.
    """
    retained_fields = EVENT_PAYLOAD_SPECS[event.event_type].projection
    payload = {field: event.payload[field] for field in retained_fields if field in event.payload}
    record_type = payload.get("record_type")
    port = payload.get("port")
    if record_type in {
        "decision_record",
        "authority_decision",
        "decision_request",
        "authority_request_record",
    } or port in {
        "decision_record",
        "authority_decision",
        "decision_request",
        "authority_request_record",
    }:
        nested_value = event.payload.get("value")
        if isinstance(nested_value, Mapping):
            decision_value: dict[str, Any] = {
                field: nested_value[field]
                for field in DECISION_RECORD_VALUE_FIELDS
                if field in nested_value
            }
            if decision_value:
                payload["value"] = decision_value
    if event.event_type in {"output_record_accepted", "file_state_accepted"}:
        payload["graph_position"] = event.position
        payload["run_id"] = event.run_id
    if event.event_type == "output_record_accepted" and record_type == "file_state":
        # Cleanup records are emitted through both the generic output-record
        # audit event and the canonical file-state event. Retain the Git
        # identity on the former so the two durable facts replay as one
        # immutable FileStateRecord rather than conflicting.
        if "git" in event.payload:
            payload["git"] = event.payload["git"]
    if record_type == "decision_answer" and "schema_version" in event.payload:
        # Decision answers bind an exact versioned answer schema.  Unlike
        # legacy accepted records, that version participates in projection
        # validation and must survive the bounded replay shape.
        payload["schema_version"] = event.payload["schema_version"]
    return event.model_copy(update={"payload": payload})


def assign_projection_snapshot(
    row: GraphProjectionSnapshotModel,
    run_id: str,
    projection: GraphProjection,
    position: int,
    *,
    events: list[EventEnvelope] | None = None,
) -> None:
    row.run_id = run_id
    row.position = position
    row.run_state = query_run_state(projection)
    if events is None:
        decisions = dict(project_decision_view_from_projection(projection))
    else:
        decisions = dict(project_decision_view(events))
    decisions["task_verifications"] = {
        region: authority.model_dump(mode="json")
        for region, authority in task_verification_authority_view(projection).items()
    }
    decisions["exhausted_units"] = exhausted_unit_summaries_view(projection)
    decisions["task_units"] = task_unit_progress_view(projection)
    bounded, metadata = _bounded_pydantic_owner_for_storage(
        {
            "node_states": dict(node_states_view(projection)),
            "task_states": dict(task_states_view(projection)),
            "leases": project_leases([], projection=projection),
            "ready_nodes": sorted(ready_nodes_view(projection)),
            "scheduler": dict(project_scheduler_view([], projection=projection)),
            "lease_view": dict(project_lease_view([], projection=projection)),
            "decisions": decisions,
        },
        _ProjectionOwnerReadModel,
        "graph",
    )
    row.node_states = cast(dict[str, str], bounded["node_states"])
    row.task_states = cast(dict[str, str], bounded["task_states"])
    row.leases = cast(dict[str, dict[str, Any]], bounded["leases"])
    row.ready_nodes = cast(list[str], bounded["ready_nodes"])
    row.scheduler = cast(dict[str, Any], bounded["scheduler"])
    row.lease_view = cast(dict[str, Any], bounded["lease_view"])
    row.decisions = {
        **cast(dict[str, Any], bounded["decisions"]),
        _READ_CONTRACT_KEY: {
            "revision": GRAPH_READ_CONTRACT_REVISION,
            "collections": metadata,
        },
    }
    _pack_projection_snapshot_row(row)


def assign_projection_checkpoint(
    row: GraphProjectionCheckpointModel,
    run_id: str,
    projection: GraphProjection,
    position: int,
) -> None:
    checkpoint = projection_to_checkpoint(projection, position=position)
    envelope = ProjectionCheckpointEnvelope.model_validate(checkpoint)
    row.run_id = run_id
    row.position = position
    row.projection_schema_version = PROJECTION_SCHEMA_VERSION
    row.terminal = _is_terminal_run_state(query_run_state(projection))
    row.checksum = envelope.checksum
    row.envelope = checkpoint


def _projection_from_events(events: list[EventEnvelope]) -> GraphProjection:
    """Build a checkpoint from the same retained event shape used by appends.

    Runtime recovery may need full envelopes for command planning, but a
    durable projection must not depend on fields excluded from its bounded
    rebuild reader.
    """
    projection = initial_projection()
    for event in events:
        projection = reduce_event(
            projection,
            _projection_event(event),
            enforce_relationships=True,
        )
    return projection


def projection_from_checkpoint_row(row: GraphProjectionCheckpointModel) -> GraphProjection:
    raw_projection = row.envelope
    envelope = ProjectionCheckpointEnvelope.model_validate(raw_projection)
    if envelope.position != row.position:
        raise ValueError("projection checkpoint position does not match its owner row position")
    if envelope.checksum != row.checksum:
        raise ValueError("projection checkpoint checksum does not match its owner row checksum")
    projection = projection_from_checkpoint(raw_projection)
    if row.terminal != _is_terminal_run_state(query_run_state(projection)):
        raise ValueError("projection checkpoint terminal metadata does not match its state")
    return projection


_projection_from_checkpoint_row = projection_from_checkpoint_row


def _projection_snapshot_revision_is_current(
    row: GraphProjectionSnapshotModel | None,
) -> bool:
    if row is None:
        return False
    raw_contract = row.decisions.get(_READ_CONTRACT_KEY)
    if not isinstance(raw_contract, dict):
        return False
    revision = cast(dict[str, Any], raw_contract).get("revision")
    return type(revision) is int and revision == GRAPH_READ_CONTRACT_REVISION


def _events_position(events: list[EventEnvelope]) -> int:
    if not events:
        return 0
    return max(event.position for event in events)


def _is_terminal_run_state(run_state: str | None) -> bool:
    return run_state in {"completed", "failed", "cancelled"}


def _node_detail_summaries_from_events(
    run_id: str,
    events: list[EventEnvelope],
    *,
    position: int,
) -> dict[str, GraphNodeDetailSummary]:
    from orchestrator.graph_runtime.maintained_writers import apply_node_detail_events

    return apply_node_detail_events(
        run_id,
        events,
        position=position,
        existing_node_ids=set(),
        summaries={},
        edge_ports={},
    )


# Kept as a supported pure reducer for parity probes; the durable rebuild above
# intentionally uses its bounded keyset writer instead.
node_detail_summaries_from_events = _node_detail_summaries_from_events


def _json_extract_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if not value:
        return value
    if value[0] not in "[{":
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _json_extract_payload_value(field: str, value: Any) -> Any:
    if field in BOOLEAN_PAYLOAD_FIELDS and value in {0, 1}:
        return bool(value)
    return _json_extract_value(value)
