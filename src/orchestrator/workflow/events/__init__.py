"""Workflow event types and emitters."""

import json
from typing import Any, cast

from orchestrator.config import normalize_persisted_agent_runner_type

from orchestrator.workflow.events.types import (
    AgentChangedEvent,
    AgentErrorEvent,
    AgentOutputEvent,
    BackMergeReverted,
    BufferingEmitter,
    ConflictResolved,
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
from orchestrator.workflow.events.logger import PersistentEventEmitter

_EVENT_TYPE_MAP: dict[str, type[WorkflowEvent]] = {
    "graph_finalization_baseline_accepted": GraphFinalizationBaselineAccepted,
    "graph_runtime_reconciled": GraphRuntimeReconciled,
    "graph_lifecycle_obligation_accepted": GraphLifecycleObligationAccepted,
    "graph_lifecycle_obligation_resolved": GraphLifecycleObligationResolved,
    "graph_runner_close_delivery_observed": GraphRunnerCloseDeliveryObserved,
    "graph_runner_evidence_observed": GraphRunnerEvidenceObserved,
    "graph_runner_runtime_observed": GraphRunnerRuntimeObserved,
    "graph_submission_gate_audited": GraphSubmissionGateAudited,
    "graph_check_workspace_observed": GraphCheckWorkspaceObserved,
    "graph_semantic_workspace_observed": GraphSemanticWorkspaceObserved,
    "run_worktree_commit_requested": RunWorktreeCommitRequested,
    "run_worktree_commit_completed": RunWorktreeCommitCompleted,
    "run_worktree_commit_failed": RunWorktreeCommitFailed,
    "agent_changed": AgentChangedEvent,
    "agent_output": AgentOutputEvent,
    "agent_error": AgentErrorEvent,
    "prune_applied": PruneApplied,
    "test_run_started": TestRunStarted,
    "test_run_completed": TestRunCompleted,
    "conflict_resolved": ConflictResolved,
    "back_merge_reverted": BackMergeReverted,
    "run_created": RunCreated,
    "run_deleted": RunDeleted,
    "run_metadata_updated": RunMetadataUpdated,
    "run_merge_back_completed": RunMergeBackCompleted,
    "run_worktree_creation_requested": RunWorktreeCreationRequested,
    "run_worktree_creation_failed": RunWorktreeCreationFailed,
    "run_worktree_updated": RunWorktreeUpdated,
    "signal_enqueued": SignalEnqueued,
    "signal_processed": SignalProcessed,
}


def deserialize_event(event_type: str, payload: str) -> WorkflowEvent:
    """Deserialize a stored event payload back to a WorkflowEvent object.

    Raises ValueError for unknown event_type strings.
    """
    cls = _EVENT_TYPE_MAP.get(event_type)
    if cls is None:
        raise ValueError(f"Unknown event type: {event_type!r}")
    normalized = _normalize_historical_runner_types(json.loads(payload))
    return cls.model_validate_json(json.dumps(normalized))


_RUNNER_TYPE_KEYS = frozenset({"runner_type", "agent_runner_type", "old_agent", "new_agent"})


def _normalize_historical_runner_types(value: Any) -> Any:
    """Map historical runner values only where JSON keys name runner fields."""
    if isinstance(value, list):
        return [_normalize_historical_runner_types(item) for item in cast(list[Any], value)]
    if not isinstance(value, dict):
        return value
    mapping = cast(dict[str, Any], value)
    normalized: dict[str, Any] = {}
    for key, item in mapping.items():
        if key in _RUNNER_TYPE_KEYS and item == "claude_sdk":
            runner_type = normalize_persisted_agent_runner_type(item)
            normalized[key] = runner_type.value if runner_type is not None else item
        else:
            normalized[key] = _normalize_historical_runner_types(item)
    return normalized


__all__ = [
    "GraphRunnerResourceSettlement",
    "GraphRunnerEvidenceObserved",
    "GraphRunnerSettledProcess",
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
]
