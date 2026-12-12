"""Workflow orchestration public exports."""

from typing import TYPE_CHECKING, Any

from orchestrator.workflow.runner_selection import ensure_executable_agent_runner
from orchestrator.workflow.errors import (
    GateBlockedError,
    InvalidTransitionError,
    RetiredAgentRunnerError,
    SupersededFanOutAttemptError,
    WorkflowError,
)

from orchestrator.workflow.locks import (
    InMemoryLockManager,
    LockManager,
    LockTimeoutError,
    TaskLockedError,
)
from orchestrator.workflow.worktree_mutations import WorktreeMutationCoordinator
from orchestrator.workflow.paths import UnsafeWorktreePathError, resolve_worktree_path
from orchestrator.workflow.events import (
    AgentChangedEvent,
    AgentErrorEvent,
    AgentOutputEvent,
    BackMergeReverted,
    BufferingEmitter,
    ConflictResolved,
    deserialize_event,
    GraphFinalizationBaselineAccepted,
    GraphRuntimeReconciled,
    GraphLifecycleObligationAccepted,
    GraphLifecycleObligationResolved,
    GraphRunnerCloseDeliveryObserved,
    GraphRunnerEvidenceObserved,
    GraphRunnerRuntimeObserved,
    GraphRunnerResourceSettlement,
    GraphRunnerSettledProcess,
    GraphSubmissionGateAudited,
    GraphCheckProcessObserved,
    GraphCheckWorkspaceObserved,
    GraphSemanticWorkspaceObserved,
    PersistentEventEmitter,
    PruneApplied,
    RunCreated,
    RunDeleted,
    RunMetadataUpdated,
    RunMergeBackCompleted,
    RunWorktreeCommitCompleted,
    RunWorktreeCommitFailed,
    RunWorktreeCommitRequested,
    RunWorktreeCreationFailed,
    RunWorktreeCreationRequested,
    RunWorktreeUpdated,
    SignalEnqueued,
    SignalProcessed,
    TestRunCompleted,
    TestRunStarted,
    WorkflowEvent,
)
from orchestrator.workflow.run_lifecycle import (
    CreateRunCommand,
    DeleteRunCommand,
    build_create_run_command,
    handle_create_run,
    handle_delete_run,
)
from orchestrator.workflow.worktree_commands import (
    CompleteRunWorktreeCommitCommand,
    FailRunWorktreeCommitCommand,
    FailRunWorktreeCreationCommand,
    RequestRunWorktreeCommitCommand,
    RequestRunWorktreeCreationCommand,
    UpdateRunWorktreeCommand,
    handle_complete_run_worktree_commit,
    handle_fail_run_worktree_commit,
    handle_fail_run_worktree_creation,
    handle_request_run_worktree_commit,
    handle_request_run_worktree_creation,
    handle_update_run_worktree,
)
from orchestrator.workflow.signals import (
    EventSignalTransport,
    GraphDriverOwnership,
    GraphLifecycleQuiescenceError,
    GraphLivenessReconciliation,
    InMemorySignalTransport,
    PendingSignal,
    SignalConsumer,
    pending_signal_runs,
    latest_runtime_observations,
    runtime_observation_progress_facts,
    SignalQueue,
    SignalTransport,
    WorkflowSignal,
)
from orchestrator.workflow.clarifications import (
    ClarificationAnswer,
    ClarificationConflictError,
    ClarificationQuestion,
    ClarificationRequest,
    ClarificationResponse,
    ClarificationValidationError,
    CompressedDecision,
    CompressedDecisions,
    build_artifact_header,
    compress_clarifications,
    decisions_from_config,
    format_clarification_artifact,
    resolve_artifact_path,
    resolve_worktree_artifact_path,
    validate_clarification_answers,
    validate_clarification_questions,
)

if TYPE_CHECKING:
    from orchestrator.graph import GraphRunOutcome
    from orchestrator.workflow.graph_driver import GraphRunDriver
    from orchestrator.workflow.graph_finalization import GraphRunFinalizer
    from orchestrator.workflow.service import WorkflowService, find_step_config, find_task_config

from orchestrator.workflow.merge_readiness import (
    Gate,
    MergeReadiness,
    evaluate_merge_readiness_gates,
)

__all__ = [
    "ensure_executable_agent_runner",
    # Engine (errors, gates, grades, transitions, condition evaluation)
    "Gate",
    "GateBlockedError",
    "GraphDriverOwnership",
    "GraphLifecycleQuiescenceError",
    "GraphLivenessReconciliation",
    "InvalidTransitionError",
    "SupersededFanOutAttemptError",
    "RetiredAgentRunnerError",
    "WorkflowError",
    "evaluate_merge_readiness_gates",
    # Locks
    "InMemoryLockManager",
    "LockManager",
    "LockTimeoutError",
    "MergeReadiness",
    "TaskLockedError",
    "WorktreeMutationCoordinator",
    # Events
    "AgentChangedEvent",
    "AgentErrorEvent",
    "AgentOutputEvent",
    "BackMergeReverted",
    "BufferingEmitter",
    "ConflictResolved",
    "deserialize_event",
    "GraphFinalizationBaselineAccepted",
    "GraphRuntimeReconciled",
    "GraphLifecycleObligationAccepted",
    "GraphLifecycleObligationResolved",
    "GraphRunnerCloseDeliveryObserved",
    "GraphRunnerEvidenceObserved",
    "GraphRunnerRuntimeObserved",
    "GraphRunnerResourceSettlement",
    "GraphRunnerSettledProcess",
    "GraphSubmissionGateAudited",
    "GraphCheckProcessObserved",
    "GraphCheckWorkspaceObserved",
    "GraphSemanticWorkspaceObserved",
    "PersistentEventEmitter",
    "PruneApplied",
    "RunCreated",
    "RunDeleted",
    "RunMetadataUpdated",
    "RunMergeBackCompleted",
    "RunWorktreeCommitCompleted",
    "RunWorktreeCommitFailed",
    "RunWorktreeCommitRequested",
    "RunWorktreeCreationFailed",
    "RunWorktreeCreationRequested",
    "RunWorktreeUpdated",
    "SignalEnqueued",
    "SignalProcessed",
    "TestRunCompleted",
    "TestRunStarted",
    "WorkflowEvent",
    # Commands
    "CompleteRunWorktreeCommitCommand",
    "CreateRunCommand",
    "DeleteRunCommand",
    "FailRunWorktreeCommitCommand",
    "FailRunWorktreeCreationCommand",
    "RequestRunWorktreeCommitCommand",
    "RequestRunWorktreeCreationCommand",
    "UpdateRunWorktreeCommand",
    "build_create_run_command",
    "handle_complete_run_worktree_commit",
    "handle_create_run",
    "handle_delete_run",
    "handle_fail_run_worktree_commit",
    "handle_fail_run_worktree_creation",
    "handle_request_run_worktree_commit",
    "handle_request_run_worktree_creation",
    "handle_update_run_worktree",
    # Signals & Runtime
    "EventSignalTransport",
    "InMemorySignalTransport",
    "PendingSignal",
    "SignalConsumer",
    "pending_signal_runs",
    "latest_runtime_observations",
    "runtime_observation_progress_facts",
    "SignalQueue",
    "SignalTransport",
    "WorkflowSignal",
    # Clarifications
    "ClarificationAnswer",
    "ClarificationConflictError",
    "ClarificationQuestion",
    "ClarificationRequest",
    "ClarificationResponse",
    "ClarificationValidationError",
    "CompressedDecision",
    "CompressedDecisions",
    "UnsafeWorktreePathError",
    "build_artifact_header",
    "compress_clarifications",
    "decisions_from_config",
    "format_clarification_artifact",
    "resolve_artifact_path",
    "resolve_worktree_artifact_path",
    "validate_clarification_answers",
    "validate_clarification_questions",
    "resolve_worktree_path",
    # Service & Completion
    "GraphRunDriver",
    "GraphRunFinalizer",
    "GraphRunOutcome",
    "WorkflowService",
    "find_step_config",
    "find_task_config",
    # Oversight reducer
]


def __getattr__(name: str) -> Any:  # noqa: ANN401
    if name == "GraphRunDriver":
        from orchestrator.workflow.graph_driver import GraphRunDriver

        return GraphRunDriver
    if name == "GraphRunFinalizer":
        from orchestrator.workflow.graph_finalization import GraphRunFinalizer

        return GraphRunFinalizer
    if name == "GraphRunOutcome":
        from orchestrator.graph import GraphRunOutcome

        return GraphRunOutcome
    if name in {"WorkflowService", "find_step_config", "find_task_config"}:
        from orchestrator.workflow.service import (
            WorkflowService,
            find_step_config,
            find_task_config,
        )

        values = {
            "WorkflowService": WorkflowService,
            "find_step_config": find_step_config,
            "find_task_config": find_task_config,
        }
        return values[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
