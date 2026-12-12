"""Run API schemas."""

from datetime import datetime
from typing import Any, Literal

from orchestrator.config import GraphExecutionBudget, PauseKind, RequiredBatchCommandPolicy

from pydantic import ConfigDict, Field, field_validator, model_validator

from orchestrator.api.schemas.base import ApiModel
from orchestrator.api.schemas.model_profiles import SelectableAgentRunnerType
from orchestrator.api.schemas.tasks import ModelTokenUsageSchema

from orchestrator.config import AgentRunnerType, MergeStrategy
from orchestrator.graph import ReliablePlanRuntimeLimits
from orchestrator.graph_runtime import GraphExecutionHistoryEntry, RunEffortAccounting


_VALID_MERGE_STRATEGIES = [e.value for e in MergeStrategy]


class EnvFileSpecSchema(ApiModel):
    path: str
    promote_on_success: bool = False


class EnvFileRequestConfig(ApiModel):
    """Env file configuration for run creation."""

    source_dir: str | None = None
    files: list[EnvFileSpecSchema] | None = None


GraphExecutionBudgetRequest = GraphExecutionBudget


class CreateRunRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")
    routine_id: str | None = None
    repo_name: str
    branch: str  # Source branch to base worktree on
    routine_embedded: dict[str, Any] | None = None
    config: dict[str, Any] = {}
    agent_runner_type: SelectableAgentRunnerType | None = None
    agent_runner_config: dict[str, Any] = {}
    env_files: EnvFileRequestConfig | None = None
    merge_strategy: str | None = None
    execution_mode: Literal["graph"] | None = None
    reliable_plan_qualification_reference: str | None = Field(
        default=None,
        pattern=r"^rpq_[A-Za-z0-9_-]{32,128}$",
    )
    reliable_plan_evaluation_reference: str | None = Field(
        default=None,
        pattern=r"^rpe_case_[A-Za-z0-9_-]{32,128}$",
    )

    @field_validator("merge_strategy", mode="before")
    @classmethod
    def validate_merge_strategy(cls, v: str | None) -> str | None:
        if v is None:
            return v
        lowered = v.lower()
        if lowered not in _VALID_MERGE_STRATEGIES:
            raise ValueError(
                f"Invalid merge_strategy '{v}'. Valid options: {', '.join(_VALID_MERGE_STRATEGIES)}"
            )
        return lowered

    @model_validator(mode="after")
    def validate_routine_source(self) -> "CreateRunRequest":
        """Ensure exactly one of routine_id or routine_embedded is provided."""
        has_id = self.routine_id is not None
        has_embedded = self.routine_embedded is not None
        if has_id == has_embedded:  # both set or neither set
            raise ValueError("Exactly one of 'routine_id' or 'routine_embedded' must be provided")
        ReliablePlanRuntimeLimits.model_validate(
            {
                key: self.config[key]
                for key in ReliablePlanRuntimeLimits.model_fields
                if key in self.config
            }
        )
        if "graph_execution_budget" in self.config:
            GraphExecutionBudgetRequest.model_validate(self.config["graph_execution_budget"])
        RequiredBatchCommandPolicy.model_validate(
            {
                key: self.config[key]
                for key in RequiredBatchCommandPolicy.model_fields
                if key in self.config
            }
        )
        return self


class ReliablePlanQualificationRequest(ApiModel):
    """Select the server-owned interaction contract to qualify."""

    model_config = ConfigDict(extra="forbid")

    interaction_contract: Literal["legacy", "decision-v1", "coding-v1"] = "legacy"
    launch: CreateRunRequest | None = None

    @model_validator(mode="after")
    def launch_matches_contract(self) -> "ReliablePlanQualificationRequest":
        if (self.interaction_contract == "coding-v1") != (self.launch is not None):
            raise ValueError("only coding-v1 requires the exact launch request")
        return self


class GradeSummaryItem(ApiModel):
    grade: str | None = None
    priority: str


class AttemptOutcome(ApiModel):
    attempt_num: int
    outcome: str | None = None


class TaskSummary(ApiModel):
    step_id: str | None = None
    task_region_id: str | None = None
    graph_state: str | None = None
    graph_progress_available: bool = False
    graph_disposition: str | None = None
    graph_blockers: list[str] = []
    graph_node_states: dict[str, str | None] = {}
    available_actions: list[str] = []
    id: str
    config_id: str
    title: str = ""
    status: str
    current_attempt: int
    max_attempts: int | None
    grade_summary: list[GradeSummaryItem] = []
    attempts_summary: list[AttemptOutcome] = []
    pending_action_type: str | None = (
        None  # "clarification" | "approval" | "task_unit_exhausted" | None
    )
    pending_clarification_count: int | None = None
    parent_task_id: str | None = None


class StepConditionSchema(ApiModel):
    when: str | None = None
    repeat_for: str | None = None


class StepSummary(ApiModel):
    pending_action_count: int = 0
    id: str
    config_id: str
    title: str = ""
    completed: bool
    tasks: list[TaskSummary]
    has_approval_gate: bool = False
    approval_status: str | None = None  # "pending" | "approved" | "rejected" | None
    skipped: bool = False
    skip_reason: str | None = None
    condition: StepConditionSchema | None = None


class RunActionAvailability(ApiModel):
    """Operator action initiation and the request inputs still required."""

    available: bool
    required_inputs: list[Literal["agent_runner"]] = []


class RunResponse(ApiModel):
    id: str
    repo_name: str
    status: str
    available_actions: list[str] | None = None
    action_availability: dict[str, RunActionAvailability] = {}
    pending_action_count: int | None = None
    pending_action_step_id: str | None = None
    pending_action_task_id: str | None = None
    pending_action_type: str | None = None
    pause_reason: str | None = None
    pause_kind: PauseKind | None = None
    resume_warnings: list[str] = []
    resume_confirmation_required: bool = False
    last_error: str | None = None
    is_graph_backed: bool = False
    routine_id: str | None = None
    routine_sha: str | None = None
    routine_source: str | None = None
    routine_embedded: dict[str, Any] | None = None
    routine_path: str | None = None
    routine_commit: str | None = None
    parent_run_id: str | None = None
    parent_slice_id: str | None = None
    oversight_state: dict[str, Any] = {}
    agent_runner_type: str | None = None
    agent_runner_type_display: str
    agent_icon: str
    agent_runner_config: dict[str, Any] = {}
    verifier_model: str | None = None
    worktree_enabled: bool = True
    worktree_path: str | None = None
    worktree_relative_path: str | None = None
    source_branch: str | None = None
    source_branch_sha: str | None = None
    intended_seed_sha: str | None = None
    merge_strategy: str | None = None
    config: dict[str, Any] = {}
    env_file_specs: list[EnvFileSpecSchema] = []
    env_source_dir: str | None = None
    steps: list[StepSummary] = []
    graph_step_summary_available: bool = True
    current_step_index: int = 0
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    agent_runner_started_at: datetime | None = None
    total_tokens_read: int = 0
    total_tokens_write: int = 0
    total_tokens_cache: int = 0
    total_duration_ms: int = 0
    total_num_actions: int = 0
    token_usage_by_model: list[ModelTokenUsageSchema] = []
    estimated_cost_usd: float | None = None
    cost_disclaimer: str | None = None


class RunListResponse(ApiModel):
    runs: list[RunResponse]


class FleetRunListResponse(ApiModel):
    runs: list[RunResponse]
    total_count: int
    running_count: int | None
    fleet_count: int
    unknown_attention_count: int
    attention_complete: bool
    status_complete: bool
    limit: int
    offset: int
    has_more: bool
    generated_at: datetime


class RunTraceExecution(GraphExecutionHistoryEntry):
    step_title: str | None = None
    task_title: str | None = None


class RunTraceResponse(ApiModel):
    run_id: str
    availability: Literal["available", "unavailable"]
    unavailable_reason: str | None = None
    graph_position: int
    executions: list[RunTraceExecution] = []
    has_more: bool = False
    next_before: int | None = None


class RunEvidenceDigestRunSummary(ApiModel):
    routine_id: str | None = None
    repo_name: str
    structure_available: bool = False
    current_step_index: int | None = None
    step_count: int | None = None
    task_count: int | None = None
    task_status_counts: dict[str, int] | None = None
    pause_reason: str | None = None
    last_error: str | None = None


class RunEvidenceDigestScheduler(ApiModel):
    graph_event_count: int
    ready_count: int
    blocked_count: int
    waiting_resource_count: int
    waiting_gate_count: int
    active_lease_count: int
    suspended_lease_count: int


class RepresentativeNodeEvidence(ApiModel):
    node_id: str
    state: str | None = None
    role: str | None = None
    title: str | None = None
    evidence_summary: str | None = None
    # ``partial`` means the bounded evidence window omitted additional facts;
    # ``unavailable`` means no current graph projection was available.
    evidence_status: Literal["complete", "partial", "unavailable", "not_requested"] = "unavailable"
    blockers: list[str] = Field(default_factory=list)


class RunEvidenceDigestMetrics(ApiModel):
    total_tokens_read: int
    total_tokens_write: int
    total_tokens_cache: int
    total_duration_ms: int
    total_num_actions: int
    estimated_cost_usd: float | None = None
    token_usage_by_model_count: int


class RunEvidenceDigestControlSignal(ApiModel):
    signal_id: int
    signal_type: str
    created_at: datetime


def _empty_digest_control_signals() -> list[RunEvidenceDigestControlSignal]:
    return []


class RunEvidenceDigestPendingAction(ApiModel):
    task_id: str | None = None
    step_id: str | None = None
    action_type: str
    clarification_request_id: str | None = None


class RunEvidenceDigestResponse(ApiModel):
    run_id: str
    status: str
    is_graph_backed: bool
    graph_position: int = 0
    graph_state: str | None = None
    agent_runner_type: str | None = None
    runner_capability_status: Literal["supported", "unsupported", "unavailable"] = "unavailable"
    pending_control_signals: list[RunEvidenceDigestControlSignal] = Field(
        default_factory=_empty_digest_control_signals
    )
    pending_control_signals_truncated: bool = False
    effort_accounting: RunEffortAccounting | None = None
    graph_facts_status: Literal["complete", "partial", "unavailable"] = "unavailable"
    generated_at: datetime
    run_summary: RunEvidenceDigestRunSummary
    blockers: list[str]
    pending_action_count: int | None = None
    pending_actions: list[RunEvidenceDigestPendingAction] | None = None
    pending_actions_truncated: bool = Field(
        default=False,
        description="When true, request the next page using pending_actions_next_offset.",
    )
    pending_actions_next_offset: int | None = None
    scheduler: RunEvidenceDigestScheduler
    representative_nodes: list[RepresentativeNodeEvidence]
    metrics: RunEvidenceDigestMetrics


class ResumeRunRequest(ApiModel):
    confirm_skip_clarifications: bool = False
    """Request to resume a paused run, optionally changing the agent."""

    agent_runner_type: SelectableAgentRunnerType | None = None
    agent_runner_config: dict[str, Any] | None = None
    resume_strategy: Literal["continue"] | None = None


class PauseRunRequest(ApiModel):
    """Operator or supervisor supplied pause diagnostics."""

    reason: str = Field(default="manual_pause", min_length=1, max_length=256)
    error_detail: str | None = Field(default=None, max_length=4096)


class MergeReadinessSnapshot(ApiModel):
    """Snapshot of merge readiness derived from branch status."""

    status: str  # "ready" | "conflicts" | "behind"
    blocking_reasons: list[str]


class MergeDispositionSnapshot(ApiModel):
    """Truthful user-facing disposition of a run branch."""

    status: Literal["merged", "ready", "no_changes", "dirty", "unfinalized", "blocked"]
    reason: str
    merge_commit: str | None = None


class BranchStatusResponse(ApiModel):
    """Response for branch status check."""

    final_commit: str | None = None
    accepted_tree: str | None = None
    behind_count: int
    ahead_count: int
    can_merge_cleanly: bool
    has_conflicts: bool
    source_branch: str
    run_branch: str
    predicted_conflict_count: int = 0
    merge_readiness: MergeReadinessSnapshot
    merge_disposition: MergeDispositionSnapshot


class BackMergeResponse(ApiModel):
    """Response for back-merge operation."""

    status: str  # "clean" | "conflicts"
    merge_commit_sha: str | None = None
    conflict_files: list[str] = []
    conflict_count: int = 0
    # Backward-compatible aliases
    merge_commit: str | None = None
    message: str | None = None


class MergeBackRequest(ApiModel):
    """Request for merge-back operation."""

    strategy: Literal["squash", "merge"] | None = None
    dirty_action: Literal["stash", "commit"] | None = None


class MergeBackResponse(ApiModel):
    """Response for merge-back operation."""

    merge_commit: str
    strategy: str
    message: str


def get_agent_runner_display_name(
    agent_runner_type: AgentRunnerType | None, agent_runner_config: dict[str, Any] | None = None
) -> str:
    """Get human-readable display name for an agent runner type.

    Args:
        agent_runner_type: The agent runner type enum value, or None

    Returns:
        Display name string for the UI
    """
    if agent_runner_type is None:
        return "No Agent Runner"

    display_map = {
        AgentRunnerType.OPENHANDS_LOCAL: "OpenHands",
        AgentRunnerType.OPENHANDS_DOCKER: "OpenHands Docker",
        AgentRunnerType.CLI_SUBPROCESS: "Claude CLI",
        AgentRunnerType.CODEX_SERVER: "Codex Server",
        AgentRunnerType.RETIRED: "Retired runner",
    }
    display_name = display_map.get(agent_runner_type, "Unknown Agent Runner")
    if agent_runner_type == AgentRunnerType.CLI_SUBPROCESS:
        command = (agent_runner_config or {}).get("command")
        if isinstance(command, str) and command.strip():
            return f"{command} CLI"
    return display_name


def get_agent_runner_icon(agent_runner_type: AgentRunnerType | None) -> str:
    """Get icon key for an agent runner type.

    Args:
        agent_runner_type: The agent runner type enum value, or None

    Returns:
        Icon key string for the UI
    """
    if agent_runner_type is None:
        return "none"

    icon_map = {
        AgentRunnerType.OPENHANDS_LOCAL: "openhands",
        AgentRunnerType.OPENHANDS_DOCKER: "docker",
        AgentRunnerType.CLI_SUBPROCESS: "cli",
        AgentRunnerType.CODEX_SERVER: "codex",
    }

    return icon_map.get(agent_runner_type, "unknown")
