"""Workflow event types for observability."""

from datetime import datetime, timezone
import math
import re
from typing import Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictFloat,
    StrictStr,
    model_validator,
)

from orchestrator.config import FailureDiagnostic
from orchestrator.config.enums import AgentRunnerType, RunStatus
from orchestrator.graph import StoredArtifactRef


class WorkflowEvent(BaseModel):
    """Base workflow event."""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    run_id: str
    event_type: str = ""


class GraphRuntimeReconciled(WorkflowEvent):
    """Canonical retry/action fact for independent graph liveness recovery."""

    event_type: str = "graph_runtime_reconciled"
    graph_position: int
    progress_fingerprint: str
    no_progress_attempts: int
    driver_generation: int
    driver_state: str
    action: str
    stalled_execution_id: str | None = None
    stall_deadline_at: datetime | None = None
    staged_count: int = 0
    witnessed_count: int = 0
    finalized_count: int = 0
    active_lease_count: int = 0
    expired_lease_count: int = 0
    disposition_counts: dict[str, int] = Field(default_factory=dict)
    root_error: str | None = None


class GraphRunnerEvidenceObserved(WorkflowEvent):
    """One adapter boundary. Private content is never embedded in the journal."""

    model_config = ConfigDict(extra="forbid")
    event_type: str = Field(
        default="graph_runner_evidence_observed", pattern="^graph_runner_evidence_observed$"
    )
    node_id: str
    execution_id: str
    lease_id: str
    unit_id: str | None
    revision: StrictInt | None = Field(ge=1)
    stage: Literal["packet", "turn_sent", "turn_acknowledged", "command", "callback"]
    artifact: StoredArtifactRef | None = None
    companion: StoredArtifactRef | None = None
    thread_id: str | None = Field(default=None, min_length=1)
    turn_id: str | None = Field(default=None, min_length=1)
    item_id: str | None = None
    exit_code: StrictInt | None = None
    request_id: StrictInt | None = None
    tool: str | None = None
    success: bool | None = None

    @model_validator(mode="after")
    def _complete(self) -> "GraphRunnerEvidenceObserved":
        if (self.unit_id is None) != (self.revision is None):
            raise ValueError("unit and revision must be recorded together")
        expected = {
            "packet": {"artifact"},
            "turn_sent": {"artifact", "thread_id"},
            "turn_acknowledged": {"thread_id", "turn_id"},
            "command": {"thread_id", "turn_id", "item_id", "exit_code", "artifact", "companion"},
            "callback": {
                "thread_id",
                "turn_id",
                "request_id",
                "tool",
                "success",
                "artifact",
                "companion",
            },
        }
        observed = {
            key for fields in expected.values() for key in fields if getattr(self, key) is not None
        }
        if observed != expected[self.stage]:
            raise ValueError("runner evidence does not match the observed stage")
        return self


class GraphRunnerCloseDeliveryObserved(WorkflowEvent):
    """Trusted exact close delivery fact, separate from runner termination."""

    event_type: str = "graph_runner_close_delivery_observed"
    execution_id: str = Field(min_length=1)
    close_request_id: str = Field(min_length=1)
    state: Literal["delivery_started", "stop_sent", "already_completed", "delivery_failed"]
    transport_session_id: str | None = None
    reason: str | None = Field(default=None, max_length=1_000)


class GraphRunnerSettledProcess(BaseModel):
    """Reusable-PID-safe identity included in a final resource receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    pid: StrictInt = Field(gt=0)
    process_create_time: StrictFloat = Field(gt=0, allow_inf_nan=False)
    command_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class GraphRunnerResourceSettlement(BaseModel):
    """Trusted post-cleanup fact; old liveness observations are insufficient."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    version: StrictInt = Field(default=1, ge=1, le=1)
    mode: Literal["reported_roots", "non_process_owning"]
    reported_roots: tuple[GraphRunnerSettledProcess, ...] = Field(default=(), max_length=32)
    non_process_owning_reason: StrictStr | None = Field(default=None, min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _complete_supported_ownership(self) -> "GraphRunnerResourceSettlement":
        if self.mode == "reported_roots":
            if not self.reported_roots or self.non_process_owning_reason is not None:
                raise ValueError(
                    "reported-root settlement requires exact roots and no non-process claim"
                )
            keys = {
                (root.pid, root.process_create_time, root.command_sha256)
                for root in self.reported_roots
            }
            if len(keys) != len(self.reported_roots):
                raise ValueError("settlement process identities must be unique")
        elif self.reported_roots or not self.non_process_owning_reason:
            raise ValueError("non-process settlement requires an explicit supported declaration")
        return self


class GraphRunnerRuntimeObserved(WorkflowEvent):
    """Canonical bounded liveness fact for one dispatched runner process."""

    event_type: str = "graph_runner_runtime_observed"
    node_id: str
    execution_id: str
    lease_id: str
    lease_generation: int
    runner_type: str = Field(default="unknown", min_length=1, max_length=128)
    capability_mode: Literal["host_process", "non_process_owning", "unsupported"] | None = None
    state: Literal[
        "preparing",
        "not_yet_reported",
        "exact_identity_available",
        "invalid_metadata",
        "unreported",
        "unsupported",
        "non_process_owning",
        "non_process_exited",
        "process_tree_quiesced",
        "never_started",
        "missing",
        "exited",
    ]
    pid: int | None = Field(default=None, gt=0)
    process_create_time: float | None = Field(default=None, allow_inf_nan=False)
    command_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(
        default="legacy runtime observation did not record a bounded reason",
        min_length=1,
        max_length=1_000,
    )
    root_error: str | None = Field(default=None, max_length=1_000)
    resource_settlement: GraphRunnerResourceSettlement | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_runtime_state(cls, value: Any) -> Any:
        """Normalize old observations without inventing exact process identity.

        Historical ``started``/``alive`` was only equivalent to the modern
        exact state when the event actually carried the complete reusable-PID
        identity. Incomplete legacy facts become an explicit failed-closed
        observation instead of being upgraded to evidence they never held.
        """
        if isinstance(value, dict):
            raw = cast(dict[str, Any], value)
        else:
            return value
        legacy_state = raw.get("state")
        if legacy_state in {"started", "alive"}:
            normalized: dict[str, Any] = dict(raw)
            if _runtime_identity_payload_is_exact(raw):
                normalized.update(
                    state="exact_identity_available",
                    reason=(
                        f"legacy {legacy_state} observation normalized after validating "
                        "exact process identity"
                    ),
                    root_error=None,
                )
            else:
                detail = (
                    f"legacy {legacy_state} observation lacked a complete valid exact "
                    "process identity"
                )
                normalized.update(
                    state="invalid_metadata",
                    pid=None,
                    process_create_time=None,
                    command_sha256=None,
                    reason=detail,
                    root_error=detail,
                )
            return normalized
        if any(
            raw.get(field) is not None for field in ("pid", "process_create_time", "command_sha256")
        ) and not _runtime_identity_payload_is_exact(raw):
            raise ValueError(
                "runner process identity must contain a positive integer PID, finite "
                "create time, and lowercase 64-hex command hash"
            )
        return raw

    @model_validator(mode="after")
    def validate_runtime_state_evidence(self) -> "GraphRunnerRuntimeObserved":
        """Bind each categorical state to the evidence it is allowed to claim."""
        identity_values = (self.pid, self.process_create_time, self.command_sha256)
        has_any_identity = any(value is not None for value in identity_values)
        has_exact_identity = all(value is not None for value in identity_values)
        if has_any_identity and not has_exact_identity:
            raise ValueError("runner process identity must be complete or absent")

        if (
            self.state
            in {
                "exact_identity_available",
                "exited",
                "process_tree_quiesced",
            }
            and not has_exact_identity
        ):
            raise ValueError(f"{self.state} requires a complete exact process identity")
        if self.state not in {
            "exact_identity_available",
            "missing",
            "exited",
            "process_tree_quiesced",
        }:
            if has_any_identity:
                raise ValueError(f"{self.state} cannot carry an exact process identity")

        error_states = {"invalid_metadata", "unreported", "never_started", "missing"}
        if self.state in error_states and self.root_error is None:
            raise ValueError(f"{self.state} requires a bounded root_error")
        if self.state not in error_states and self.root_error is not None:
            raise ValueError(f"{self.state} cannot carry root_error")
        if self.resource_settlement is not None:
            settlement = self.resource_settlement
            if settlement.mode == "non_process_owning":
                if self.state != "non_process_exited":
                    raise ValueError("non-process settlement requires non_process_exited state")
            else:
                if self.state != "exited" or not any(
                    (root.pid, root.process_create_time, root.command_sha256)
                    == (self.pid, self.process_create_time, self.command_sha256)
                    for root in settlement.reported_roots
                ):
                    raise ValueError(
                        "reported-root settlement must bind its exited process identity"
                    )
        return self


def _runtime_identity_payload_is_exact(payload: dict[str, Any]) -> bool:
    """Return whether an unvalidated event payload contains exact identity."""
    pid = payload.get("pid")
    create_time = payload.get("process_create_time")
    command_sha256 = payload.get("command_sha256")
    return (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and isinstance(create_time, (int, float))
        and not isinstance(create_time, bool)
        and math.isfinite(create_time)
        and isinstance(command_sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", command_sha256) is not None
    )


class GraphSubmissionGateAudited(WorkflowEvent):
    """Canonical bounded provenance for one graph submission-gate execution."""

    event_type: str = "graph_submission_gate_audited"
    node_id: str
    execution_id: str
    phase: str
    base_snapshot_id: str
    base_tree_sha: str
    candidate_tree_sha: str | None = None
    status: str
    failure_fingerprint: str | None = None
    report: dict[str, Any]


class GraphSemanticWorkspaceObserved(WorkflowEvent):
    """Durable ownership of one semantic runner's disposable checkout."""

    event_type: str = "graph_semantic_workspace_observed"
    node_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    lease_id: str = Field(min_length=1)
    lease_generation: int = Field(ge=1)
    ownership_id: str = Field(min_length=1, max_length=64)
    state: Literal[
        "workspace_preparing", "workspace_ready", "workspace_cleanup", "workspace_settled"
    ]
    workspace_root: str = Field(min_length=1, max_length=4096)
    checkout: str = Field(min_length=1, max_length=4096)
    reason: str | None = Field(default=None, max_length=1000)
    operator_attention_required: bool = False


class GraphCheckProcessObserved(BaseModel):
    """The most recent command admitted by a check workspace owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    state: Literal["intent", "started", "cleanup_denied", "settled"]
    source: Literal["check", "dependency"]
    argv_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    cwd: str = Field(min_length=1, max_length=4096)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)
    process_group_id: int | None = Field(default=None, gt=0)
    process_create_time: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    process_command_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class GraphCheckWorkspaceObserved(GraphSemanticWorkspaceObserved):
    """Durable checkout and supervised command ownership for a built-in check."""

    model_config = ConfigDict(extra="forbid")
    event_type: str = "graph_check_workspace_observed"
    source_worktree: str = Field(min_length=1, max_length=4096)
    process: GraphCheckProcessObserved | None = None


class AgentChangedEvent(WorkflowEvent):
    """Emitted when agent is switched on resume."""

    event_type: str = "agent_changed"
    old_agent: AgentRunnerType = AgentRunnerType.CLI_SUBPROCESS
    new_agent: AgentRunnerType = AgentRunnerType.CLI_SUBPROCESS
    old_agent_runner_config: dict[str, Any] = Field(default_factory=dict)
    new_agent_runner_config: dict[str, Any] = Field(default_factory=dict)
    reason: str = "user_changed_on_resume"


class AgentOutputEvent(WorkflowEvent):
    """Emitted when agent produces output lines."""

    event_type: str = "agent_output"
    task_id: str = ""
    attempt_num: int = 0
    lines: list[str] = Field(default_factory=list)
    line_offset: int = 0  # Starting line number of this batch
    node_id: str | None = None  # Graph node that produced this output (graph carrier only)


class AgentErrorEvent(WorkflowEvent):
    """Emitted when an agent encounters an error."""

    event_type: str = "agent_error"
    task_id: str = ""
    attempt_num: int = 0
    error_type: str = ""  # e.g., "AgentExecutionError"
    error_message: str = ""
    # Graph-managed runners do not have a legacy TaskState at their execution
    # boundary. Keep their durable activity diagnostic correlated to the
    # canonical graph node and execution attempt without introducing a second
    # graph-specific free-form error event.
    node_id: str | None = None
    execution_id: str | None = None
    failure_diagnostic: FailureDiagnostic | None = None


class PruneApplied(WorkflowEvent):
    """Emitted when a prune operation is applied to the run branch."""

    commit_sha: str = ""
    files_affected: int = 0
    hunks_removed: int = 0
    lines_removed: int = 0


class TestRunStarted(WorkflowEvent):
    """Emitted when a test run is started from the review workbench."""

    __test__ = False  # prevent pytest from collecting this class

    test_run_id: str = ""


class TestRunCompleted(WorkflowEvent):
    """Emitted when a test run completes from the review workbench."""

    __test__ = False  # prevent pytest from collecting this class

    test_run_id: str = ""
    status: str = ""  # "passed" | "failed" | "error"
    duration_ms: int | None = None


class ConflictResolved(WorkflowEvent):
    """Emitted when a conflict file is resolved."""

    file_path: str = ""
    remaining_conflicts: int = 0


class BackMergeReverted(WorkflowEvent):
    """Emitted when a back merge commit is reverted."""

    reverted_commit: str = ""
    new_head: str = ""


class RunMergeBackCompleted(WorkflowEvent):
    """Durable receipt for accepting a finalized run branch into its source."""

    event_type: str = "run_merge_back_completed"
    source_branch: str = ""
    run_branch: str = ""
    merge_commit: str = ""
    strategy: str = ""


class RunCreated(WorkflowEvent):
    """Graph run creation metadata; graph execution is stored separately."""

    model_config = ConfigDict(extra="forbid")

    event_type: str = "run_created"
    routine_id: str = ""
    project_path: str = ""
    repo_name: str = ""
    status: RunStatus = RunStatus.DRAFT
    pause_reason: str | None = None
    last_error: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    parent_run_id: str | None = None
    parent_task_id: str | None = None
    routine_sha: str | None = None
    routine_source: str | None = None
    routine_embedded: dict[str, Any] | None = None
    routine_path: str | None = None
    routine_commit: str | None = None
    parent_slice_id: str | None = None
    oversight_state: dict[str, Any] = Field(default_factory=dict)
    runner_type: str | None = None
    runner_config: dict[str, Any] = Field(default_factory=dict)
    verifier_model: str | None = None
    worktree_enabled: bool = True
    worktree_path: str | None = None
    delete_worktree_on_completion: bool = False
    source_branch: str | None = None
    source_branch_sha: str | None = None
    intended_seed_sha: str | None = None
    merge_strategy: str | None = None
    env_file_specs: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    env_source_dir: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    agent_runner_started_at: str | None = None
    total_duration_ms: int = 0
    total_num_actions: int = 0
    token_usage_by_model: list[dict[str, Any]] | None = None


class RunDeleted(WorkflowEvent):
    """Emitted when a user deletes a run."""

    event_type: str = "run_deleted"
    deleted_by: str | None = None
    reason: str | None = None


class RunWorktreeUpdated(WorkflowEvent):
    """Worktree metadata assigned to a run after worktree creation."""

    event_type: str = "run_worktree_updated"
    worktree_path: str
    source_branch_sha: str | None = None


class RunWorktreeCreationRequested(WorkflowEvent):
    """Emitted before attempting to create or recover a run worktree."""

    event_type: str = "run_worktree_creation_requested"
    repo_name: str
    source_branch: str


class RunWorktreeCreationFailed(WorkflowEvent):
    """Emitted when required run worktree setup fails."""

    event_type: str = "run_worktree_creation_failed"
    error: str


class RunWorktreeCommitRequested(WorkflowEvent):
    """Emitted before orchestrator auto-commits run worktree changes."""

    event_type: str = "run_worktree_commit_requested"
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    reason: str | None = None
    head_before: str | None = None


class GraphFinalizationBaselineAccepted(WorkflowEvent):
    """The worktree tree accepted before a graph's first execution command."""

    event_type: str = "graph_finalization_baseline_accepted"
    worktree_path: str = Field(min_length=1)
    accepted_tree_sha: str = Field(min_length=1)
    head_commit: str = Field(min_length=1)
    branch_ref: str | None = None


class RunWorktreeCommitCompleted(WorkflowEvent):
    """Emitted after orchestrator auto-commit completes or no-ops."""

    event_type: str = "run_worktree_commit_completed"
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    created_commit: bool = False
    reason: str | None = None
    head_before: str | None = None
    head_after: str | None = None
    commit_sha: str | None = None
    accepted_tree_sha: str | None = None


class RunWorktreeCommitFailed(WorkflowEvent):
    """Emitted when orchestrator auto-commit fails."""

    event_type: str = "run_worktree_commit_failed"
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    error: str
    reason: str | None = None
    head_before: str | None = None


class RunMetadataUpdated(WorkflowEvent):
    """Partial run metadata update emitted by runner infrastructure."""

    event_type: str = "run_metadata_updated"
    runner_config_delta: dict[str, Any] = Field(default_factory=dict)


class SignalEnqueued(WorkflowEvent):
    """Emitted when a signal is enqueued for a run."""

    event_type: str = "signal_enqueued"
    signal_type: Literal["run_start", "resume", "pause", "cancel"]
    payload: dict[str, Any] | None = None


class SignalProcessed(WorkflowEvent):
    """Emitted when a signal has been consumed, linking back to its origin event."""

    event_type: str = "signal_processed"
    enqueued_position: int = 0


class GraphLifecycleObligationAccepted(WorkflowEvent):
    """Durable graph-owned work accepted from one lifecycle signal."""

    event_type: str = "graph_lifecycle_obligation_accepted"
    obligation_id: str
    signal_type: Literal["run_start", "resume", "pause", "cancel"]
    enqueued_position: int
    payload: dict[str, Any] = Field(default_factory=dict)


class GraphLifecycleObligationResolved(WorkflowEvent):
    """Applied or blocked receipt for an accepted graph obligation."""

    event_type: str = "graph_lifecycle_obligation_resolved"
    obligation_id: str
    status: Literal["applied", "blocked"]
    last_error: str | None = None


class BufferingEmitter:
    """Event emitter that buffers events in memory.

    Implements the historical EventEmitter protocol. Events can be retrieved
    after a decision call for persistence.
    """

    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def emit(self, event: WorkflowEvent) -> None:
        self.events.append(event)

    def drain(self) -> list[WorkflowEvent]:
        """Return all buffered events and clear the buffer."""
        events = self.events
        self.events = []
        return events
