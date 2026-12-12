"""Graph HTTP request and response schemas.

The router owns presentation and query behavior; this module owns only the
request/response models and their validation contracts.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, model_validator

from orchestrator.api.schemas.base import ApiModel
from orchestrator.graph import Actor, PatchCommandFields, RecordDecisionCommand, RecordSelector
from orchestrator.graph_runtime.store import PydanticCollectionContract

_GRAPH_IDENTIFIER_PATTERN = r"^[A-Za-z0-9_.:-]+$"
MAX_GRAPH_PATCH_TEXT_CHARS = 4_000

GraphIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=200, pattern=_GRAPH_IDENTIFIER_PATTERN),
]
ArtifactHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
DecisionNodeIdentifier = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S+$")]
DecisionValue = Annotated[str, Field(min_length=1, max_length=64)]
NonEmptyString = Annotated[str, Field(min_length=1, pattern=r".*\S.*")]


class GraphEventResponse(ApiModel):
    event_id: str
    event_type: str
    run_id: str
    position: int
    timestamp: str
    payload: dict[str, Any]
    payload_truncated: bool = False
    payload_original_bytes: int | None = None
    payload_sha256: str | None = None


class GraphReadPageMetadataResponse(ApiModel):
    owner: str | None = None
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    original_bytes: int | None = None
    sha256: str | None = None
    fields: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class GraphProjectionResponse(ApiModel):
    run_id: str
    event_count: int
    run_state: str | None
    node_states: dict[str, str]
    task_states: dict[str, str]
    leases: dict[str, dict[str, Any]]
    ready_nodes: list[str]
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class GraphTopologyNodeResponse(ApiModel):
    task_region_id: str | None = None
    node_id: str
    kind: str | None = None
    role: str | None = None
    state: str | None = None
    contract: dict[str, Any] | None = None


class GraphTopologyBoundRecordResponse(ApiModel):
    record_id: str
    record_type: str | None = None
    record_kind: str | None = None
    schema_: str | None = Field(default=None, alias="schema")
    producer_node_id: str | None = None
    producer_port: str | None = None
    position: int | None = None


class GraphTopologyBindingResponse(ApiModel):
    edge_id: str | None = None
    to_node_id: str | None = None
    to_port: str | None = None
    record_ids: list[str]
    bound_at_position: int | None = None
    record_bound_positions: dict[str, int] | None = None
    binding_policy: str | None = None
    trigger: str | None = None


class GraphTopologyEdgeResponse(ApiModel):
    edge_id: str
    from_node_id: str
    from_node_kind: str | None = None
    from_node_role: str | None = None
    from_port: str
    to_node_id: str
    to_port: str
    required: bool
    dependency_type: str
    accepted_record_selector: RecordSelector | None = None
    metadata: dict[str, Any]
    source_port_contract: dict[str, Any] | None = None
    target_port_contract: dict[str, Any] | None = None
    record_types: list[str]
    binding: GraphTopologyBindingResponse | None = None
    bound_records: list[GraphTopologyBoundRecordResponse]


class GraphTopologyResponse(ApiModel):
    run_id: str
    event_count: int
    nodes: list[GraphTopologyNodeResponse]
    edges: list[GraphTopologyEdgeResponse]
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    partial: bool = False
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class SchedulerBlockedNodeResponse(ApiModel):
    node_id: str
    reason: str


class SchedulerViewResponseBody(ApiModel):
    ready: Annotated[list[str], PydanticCollectionContract("list", 100, "self")]
    blocked: Annotated[
        list[SchedulerBlockedNodeResponse],
        PydanticCollectionContract("list", 100, "node_id"),
    ]
    waiting_resources: Annotated[
        list[SchedulerBlockedNodeResponse],
        PydanticCollectionContract("list", 100, "node_id"),
    ]
    waiting_gates: Annotated[
        list[SchedulerBlockedNodeResponse],
        PydanticCollectionContract("list", 100, "node_id"),
    ]


class LeaseViewEntryResponse(ApiModel):
    lease_id: str
    node_id: str
    generation: int | None = None
    state: str
    execution_id: str | None = None
    expires_at: str | None = None


class LeaseViewResponse(ApiModel):
    active: list[LeaseViewEntryResponse]
    suspended: list[LeaseViewEntryResponse]


class PendingGateDecisionResponse(ApiModel):
    node_id: str
    gate_type: str
    prompt: str | None = None
    options: Annotated[list[str] | None, PydanticCollectionContract("list", 50, "self")] = None
    default_option: str | None = None
    consequence_summary: str | None = None
    expires_at: str | None = None
    requested_authority: Annotated[
        list[str] | None, PydanticCollectionContract("list", 50, "self")
    ] = None
    target_node_id: str | None = None
    target_region_id: str | None = None


class AppealDecisionResponse(ApiModel):
    node_id: str
    state: str
    outcome: str | None = None


class ReviewReadinessResponse(ApiModel):
    ready: bool
    blockers: Annotated[list[str], PydanticCollectionContract("list", 100, "self")]


class DecisionViewResponse(ApiModel):
    run_id: str
    event_count: int
    graph_position: int
    pending_gates: Annotated[
        list[PendingGateDecisionResponse],
        PydanticCollectionContract("list", 100, "node_id"),
    ]
    appeals: Annotated[
        list[AppealDecisionResponse],
        PydanticCollectionContract("list", 100, "node_id"),
    ]
    review: ReviewReadinessResponse
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class RecordGraphDecisionRequest(RecordDecisionCommand):
    """HTTP ingress reuses the strict domain decision command schema."""

    node_id: DecisionNodeIdentifier
    expected_graph_position: int = Field(ge=0)
    decision: DecisionValue
    # A client label is accepted for compatibility; the server replaces it
    # with the authenticated operator identity before issuing the command.
    decider: Actor | NonEmptyString
    record_id: DecisionNodeIdentifier | None = None


class RecordGraphDecisionResponse(ApiModel):
    run_id: str
    graph_position: int
    events: list[GraphEventResponse]
    decision_view: DecisionViewResponse


class ResolveTaskUnitRequest(ApiModel):
    """An operator's resolution of a task unit that spent its revisions.

    `extend` grants more revisions, with optional guidance for the worker;
    `accept` takes the current candidate over its failing evaluations. Cancel
    the run with the run's cancel action instead. Copy expected_revision from
    the pending action's details.revision. It is required after an operator
    has already extended this unit.
    """

    model_config = ConfigDict(extra="forbid")

    action: Literal["extend", "accept"]
    expected_revision: int | None = Field(default=None, ge=1, strict=True)
    budget_extension: int | None = Field(default=None, ge=1, le=10)
    guidance: str | None = Field(default=None, max_length=4_000)
    reason: str | None = Field(default=None, max_length=4_000)

    @model_validator(mode="after")
    def extension_matches_action(self) -> "ResolveTaskUnitRequest":
        if self.action == "extend" and self.budget_extension is None:
            raise ValueError("extend requires budget_extension (1-10)")
        if self.action == "accept" and self.budget_extension is not None:
            raise ValueError("accept takes no budget_extension")
        return self


class ResolveTaskUnitResponse(ApiModel):
    run_id: str
    unit_id: str
    action: Literal["extend", "accept"]
    graph_position: int
    resumed: bool
    events: list[GraphEventResponse]


class SchedulerViewResponse(ApiModel):
    run_id: str
    event_count: int
    scheduler: SchedulerViewResponseBody
    leases: LeaseViewResponse
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class GraphHealthCountsResponse(ApiModel):
    ready: int | None
    blocked: int | None
    waiting_resources: int | None
    waiting_gates: int | None
    active_leases: int | None
    suspended_leases: int | None
    expired_leases: int | None
    failed_nodes: int | None
    final_blockers: int | None
    patches_accepted: int | None
    patches_rejected: int | None
    verifier_passed: int | None
    verifier_failed: int | None
    pending_gates: int | None


class GraphHealthFailedNodeResponse(ApiModel):
    node_id: str
    reason: str


class GraphHealthExpiredLeaseResponse(ApiModel):
    lease_id: str
    node_id: str
    reason: str


class GraphHealthBlockerResponse(ApiModel):
    node_id: str
    kind: str
    reason: str


class GraphHealthPatchDecisionResponse(ApiModel):
    patch_id: str
    decision: Literal["accepted", "rejected"]
    reason: str | None = None


class GraphHealthVerifierResultResponse(ApiModel):
    node_id: str
    candidate_id: str
    candidate_id_hashed: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    candidate_id_original_chars: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    candidate_id_original_bytes: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    candidate_id_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    verdict: Literal["passed", "failed"]


class GraphHealthVerifierResponse(ApiModel):
    passed: int | None
    failed: int | None
    recent: list[GraphHealthVerifierResultResponse]


class GraphHealthPendingGateResponse(ApiModel):
    node_id: str
    gate_type: str


class GraphHealthResponse(ApiModel):
    run_id: str
    event_count: int
    run_state: str | None
    status: str
    health_status: Literal["partial", "complete", "unavailable"]
    facts_status: Literal["partial", "complete", "unavailable"]
    unavailable_checks: list[str]
    section_status: dict[str, Literal["partial", "complete", "unavailable"]]
    counts: GraphHealthCountsResponse
    failed_nodes: list[GraphHealthFailedNodeResponse]
    expired_leases: list[GraphHealthExpiredLeaseResponse]
    blockers: list[GraphHealthBlockerResponse]
    recent_patch_decisions: list[GraphHealthPatchDecisionResponse]
    verifier: GraphHealthVerifierResponse
    pending_gates: list[GraphHealthPendingGateResponse]
    review_blockers: list[str]
    detail_meta: dict[str, dict[str, int | bool]]


class GraphGateCleanupIssueResponse(ApiModel):
    """A current gate cleanup or checkout requiring attention."""

    node_id: str
    execution_id: str
    phase: Literal["baseline", "submission"] | None
    state: Literal["cleanup_denied", "workspace_preparing", "workspace_cleanup"]
    reason: str
    process_group_id: int | None
    checkout: str | None


class GraphSemanticWorkspaceIssueResponse(ApiModel):
    """One semantic runner workspace whose ownership remains unresolved."""

    node_id: str
    execution_id: str
    lease_id: str
    lease_generation: int
    ownership_id: str
    state: Literal["workspace_preparing", "workspace_ready", "workspace_cleanup"]
    workspace_root: str
    checkout: str
    reason: str


class GraphGateCleanupStatusResponse(ApiModel):
    """Current cleanup facts for the dashboard's bounded polling path."""

    gate_cleanup_issue: GraphGateCleanupIssueResponse | None
    gate_cleanup_issue_status: Literal["complete", "partial"]
    semantic_workspace_issues: list[GraphSemanticWorkspaceIssueResponse]
    semantic_workspace_issue_status: Literal["complete", "partial"]


class GraphRuntimeHealthResponse(ApiModel):
    """Bounded durable runtime ownership and submission protocol readback."""

    run_id: str
    graph_position: int
    driver: dict[str, Any] | None
    attempt_counts: dict[str, int]
    attempts: list[dict[str, Any]]
    attempts_truncated: bool
    lease_counts: dict[str, int]
    runner_runtime: list[dict[str, Any]]
    runner_runtime_truncated: bool
    dispositions: dict[str, int]
    gate_audits: list[dict[str, Any]]
    next_gate_audit_cursor: int | None
    gate_cleanup_issue: GraphGateCleanupIssueResponse | None
    gate_cleanup_issue_status: Literal["complete", "partial"]
    semantic_workspace_issues: list[GraphSemanticWorkspaceIssueResponse]
    semantic_workspace_issue_status: Literal["complete", "partial"]


class ResolveValidationEnvironmentBlockageRequest(ApiModel):
    expected_graph_position: int = Field(ge=0)
    node_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    recovery_id: str = Field(min_length=1)
    snapshot_selection: Literal["baseline", "rejected_candidate"]


class ResolveValidationEnvironmentBlockageResponse(ApiModel):
    run_id: str
    graph_position: int
    resolution_id: str
    status: Literal["restoration_pending"]


class CrashBarrierStatusResponse(ApiModel):
    """Bounded file-backed crash-drill status for one exact run."""

    run_id: str
    enabled: bool
    state: dict[str, Any] | None


def _empty_dict_items() -> list[dict[str, Any]]:
    return []


def _empty_str_items() -> list[str]:
    return []


def _empty_verifier_items() -> list[str | dict[str, Any]]:
    return []


class NodeDetailResponse(ApiModel):
    graph_position: int | None = None
    run_id: str
    node_id: str
    kind: str | None
    role: str | None
    state: str | None
    task_region_id: str | None = None
    base_snapshot_selection: dict[str, str | None] | None = None
    resolved_base_snapshot_id: str | None = None
    snapshot_authority: dict[str, Any] | None = None
    contract: dict[str, Any] | None = None
    resource_claims: list[dict[str, Any]] = Field(default_factory=_empty_dict_items)
    allowed_actions: list[str] = Field(default_factory=_empty_str_items)
    preconditions: list[str] = Field(default_factory=_empty_str_items)
    command_definition: dict[str, Any] | None = None
    input_ports: dict[str, list[str]]
    output_records: list[dict[str, Any]]
    file_state_records: list[dict[str, Any]]
    active_lease: dict[str, Any] | None
    callback_history: list[GraphEventResponse]
    events: list[GraphEventResponse]
    prompt_summary: dict[str, Any] | None = None
    semantic_stage: str | None = None
    objective: str | None = None
    work_mode: str | None = None
    scope: str | None = None
    bound_requirement_ids: list[str] = Field(default_factory=_empty_str_items)
    correction_reason: str | None = None
    planning_horizon: int | None = None
    declared_artifacts: list[dict[str, Any]] = Field(default_factory=_empty_dict_items)
    declared_batch_ids: list[str] = Field(default_factory=_empty_str_items)
    deterministic_checks: list[dict[str, Any]] = Field(default_factory=_empty_dict_items)
    verifier_obligations: list[str | dict[str, Any]] = Field(default_factory=_empty_verifier_items)
    readiness_reason: str | None = None
    usage_summary: dict[str, Any] = Field(default_factory=dict)
    hydration_summary: dict[str, Any] | None = None
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class FileStatePathResponse(ApiModel):
    path: str
    classification: str | None = None
    reason: str | None = None
    source: str | None = None
    matched_rule: str | None = None
    needs_gatekeeper: bool = False


class FileStateGatekeeperVerdictResponse(ApiModel):
    path: str
    verdict: str
    classification: str | None = None
    rationale: str | None = None
    confidence: float | None = None
    model_id: str | None = None


class FileStateDiffSummaryResponse(ApiModel):
    files_changed: int
    additions: int | None = None
    deletions: int | None = None


class FileStateBoundaryResponse(ApiModel):
    record_id: str
    node_id: str | None = None
    snapshot_id: str
    snapshot_type: str
    verdict: str | None = None
    classification_counts: dict[str, int]
    captured_paths: list[FileStatePathResponse]
    # Source-entry counts are not unique-path counts: producer payloads may
    # repeat a path across classification/residue source arrays.
    captured_source_entries_total: int
    captured_paths_truncated: bool
    rejected_paths: list[FileStatePathResponse]
    rejected_source_entries_total: int
    rejected_paths_truncated: bool
    gatekeeper_verdicts: list[FileStateGatekeeperVerdictResponse]
    gatekeeper_verdicts_total: int | None
    gatekeeper_verdicts_truncated: bool
    gatekeeper_facts_total: int
    gatekeeper_facts_truncated: bool
    diff_summary: FileStateDiffSummaryResponse | None = None
    diff_summary_available: bool = False


class FileStateNodeReportResponse(ApiModel):
    node_id: str
    boundaries: list[FileStateBoundaryResponse]


class FileStateReportResponse(ApiModel):
    run_id: str
    """Number of matching canonical events in this page, not total graph history."""
    event_count: int
    from_position: int
    has_more: bool
    next_position: int | None = None
    path_limit: int
    nodes: list[FileStateNodeReportResponse]
    """Gatekeeper summary for this page only; it is never represented as global state."""
    gatekeeper_scope: Literal["page"] = "page"
    gatekeeper_metrics_truncated: bool = False
    orphan_gatekeeper_fact_count: int = 0
    gatekeeper: dict[str, Any] | None = None


class GraphPatchIdentifierTruncationResponse(ApiModel):
    index: int
    original_chars: int
    sha256: str


class GraphPatchNestedIdentifierTruncationResponse(ApiModel):
    path: str
    original_chars: int
    sha256: str


class GraphPatchAttemptResponse(ApiModel):
    patch_id: str
    patch_id_truncated: bool = False
    patch_id_original_chars: int | None = None
    patch_id_sha256: str | None = None
    proposed_by_node_id: str | None = None
    proposed_by_node_id_truncated: bool = False
    proposed_by_node_id_original_chars: int | None = None
    proposed_by_node_id_sha256: str | None = None
    base_graph_position: int | None = None
    current_graph_position: int
    status: Literal["proposed", "accepted", "rejected", "superseded"]
    rejection_reason: str | None = None
    diagnostics: dict[str, Any] | None = None
    read_set_diff: dict[str, Any] | None = None
    accepted_event_id: str | None = None
    accepted_position: int | None = None
    rejected_event_id: str | None = None
    rejected_position: int | None = None
    created_node_ids: list[str] = Field(default_factory=list)
    created_node_ids_total: int = 0
    created_node_ids_truncated: bool = False
    created_node_id_truncations: list[GraphPatchIdentifierTruncationResponse] = Field(
        default_factory=lambda: list[GraphPatchIdentifierTruncationResponse]()
    )
    created_edge_ids: list[str] = Field(default_factory=list)
    created_edge_ids_total: int = 0
    created_edge_ids_truncated: bool = False
    created_edge_id_truncations: list[GraphPatchIdentifierTruncationResponse] = Field(
        default_factory=lambda: list[GraphPatchIdentifierTruncationResponse]()
    )
    operations: list[dict[str, Any]] = []
    operations_total: int = 0
    operations_truncated: bool = False
    requirements: list[Any] = Field(default_factory=list)
    requirements_total: int = 0
    requirements_truncated: bool = False
    reasons: list[str] = Field(default_factory=list)
    reasons_total: int = 0
    reasons_truncated: bool = False
    evidence: list[Any] = Field(default_factory=list)
    evidence_total: int = 0
    evidence_truncated: bool = False
    text_truncated: bool = False
    max_text_chars: int = MAX_GRAPH_PATCH_TEXT_CHARS
    payload_truncated: bool = False
    payload_truncation_reasons: list[str] = Field(default_factory=list)
    nested_identifier_truncations: list[GraphPatchNestedIdentifierTruncationResponse] = Field(
        default_factory=lambda: list[GraphPatchNestedIdentifierTruncationResponse]()
    )
    nested_identifier_truncations_truncated: bool = False


class GraphPatchAttemptsResponse(ApiModel):
    run_id: str
    current_graph_position: int
    attempts: list[GraphPatchAttemptResponse]
    has_more: bool
    next_position: int | None = None
    limit: int
    orphan_outcome_count: int = 0
    capped_fact_count: int = 0
    partial: bool = False


class SubmitGraphPatchRequest(PatchCommandFields):
    """HTTP ingress composes the strict shared graph patch fields."""

    patch_id: GraphIdentifier | None = None
    base_graph_position: int | None = Field(default=None, ge=0)
    ops: list[dict[str, Any]] = Field(...)
    rationale_record_id: GraphIdentifier | None = None


class SubmitGraphPatchResponse(ApiModel):
    run_id: str
    graph_position: int
    accepted: bool
    patch_id: str
    events: list[GraphEventResponse]


class FinalInvariantBlockerResponse(ApiModel):
    kind: str
    reason: str
    node_id: str | None = None
    edge_id: str | None = None
    to_port: str | None = None
    proposal_id: str | None = None
    requirement_id: str | None = None
    revision_id: str | None = None
    task_region_id: str | None = None
    state: str | None = None
    support_ids: list[str] | None = None
    run_id: str | None = None
    outbox_id: int | None = None
    outbox_event_id: str | None = None
    outbox_kind: str | None = None
    outbox_last_error: str | None = None
    outbox_attempts: int | None = None


class FinalInvariantBlockersResponse(ApiModel):
    run_id: str
    event_count: int
    blockers: list[FinalInvariantBlockerResponse]
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    partial: bool = False
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)


class GraphRegionResponse(ApiModel):
    task_region_id: str
    state: str
    blockers: list[FinalInvariantBlockerResponse]
    accepted_snapshot: dict[str, Any] | None = None
    current_candidate_snapshot: dict[str, Any] | None = None
    rejected_snapshots: list[dict[str, Any]] = Field(default_factory=_empty_dict_items)


class GraphRegionsResponse(ApiModel):
    run_id: str
    event_count: int
    regions: list[GraphRegionResponse]
    truncated: bool = False
    total_known: int = 0
    next_cursor: str | int | None = None
    partial: bool = False
    collection_meta: dict[str, GraphReadPageMetadataResponse] = Field(default_factory=dict)
