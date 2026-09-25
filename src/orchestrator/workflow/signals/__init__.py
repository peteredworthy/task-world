"""Workflow signal handling and runtime execution."""

from orchestrator.workflow.signals.signals import (
    EventSignalTransport,
    InMemorySignalTransport,
    PendingSignal,
    SignalForInactiveRunError,
    SignalQueue,
    SignalTransport,
    WorkflowSignal,
)
from orchestrator.workflow.signals.handlers import (
    build_registry,
    signal_handler,
)
from orchestrator.workflow.signals.runtime import (
    ExecutorCallbacks,
    LoopAction,
    NoTaskReason,
    RunWorkflow,
    resolve_no_task_action,
)

# Consumer must be imported AFTER signals.signals and handlers are loaded
# to avoid circular imports (handlers.py imports WorkflowSignal from this __init__)
from orchestrator.workflow.signals.consumer import (
    GraphDriverOwnership,
    GraphLifecycleQuiescenceError,
    GraphLivenessReconciliation,
    SignalConsumer,
    pending_signal_runs,
    latest_runtime_observations,
    runtime_observation_progress_facts,
)

__all__ = [
    "EventSignalTransport",
    "ExecutorCallbacks",
    "GraphDriverOwnership",
    "GraphLifecycleQuiescenceError",
    "GraphLivenessReconciliation",
    "InMemorySignalTransport",
    "LoopAction",
    "NoTaskReason",
    "PendingSignal",
    "RunWorkflow",
    "SignalConsumer",
    "pending_signal_runs",
    "latest_runtime_observations",
    "runtime_observation_progress_facts",
    "SignalForInactiveRunError",
    "SignalQueue",
    "SignalTransport",
    "WorkflowSignal",
    "build_registry",
    "resolve_no_task_action",
    "signal_handler",
]
