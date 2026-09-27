"""Pure decisions for the legacy run lifecycle.

The graph kernel owns graph runs. This policy accepts only legacy run facts;
callers supply an action and context, never an old/new status pair.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal
import enum

from pydantic import BaseModel, ConfigDict

from orchestrator.config import RoutineConfig
from orchestrator.config.enums import AgentRunnerType, RunStatus, TaskStatus
from orchestrator.state import Run
from orchestrator.workflow.events import FanOutChildrenReset, RunStatusChanged


class LegacyRunAction(StrEnum):
    START = "start"
    STOP = "stop"
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    FAIL = "fail"
    COMPLETE = "complete"
    RUNNER_LOST = "runner_lost"
    REFRESH_PAUSE = "refresh_pause"
    WORKTREE_SETUP_FAILED = "worktree_setup_failed"
    WORKTREE_RESET_FAILED = "worktree_reset_failed"
    REOPEN_AFTER_FORCE_ACCEPT = "reopen_after_force_accept"
    RECOVER_TO_TASK = "recover_to_task"


class LegacyTaskRunAction(StrEnum):
    """Cross-boundary admission for a legacy task action within a run."""

    START_ATTEMPT = "start_attempt"
    EXECUTE_SCRIPT = "execute_script"
    SUBMIT_FOR_VERIFICATION = "submit_for_verification"
    CHECK_SUBMISSION = "check_submission"
    APPLY_SUBMISSION = "apply_submission"
    CHECK_VERIFICATION = "check_verification"
    COMPLETE_VERIFICATION = "complete_verification"
    REVERT_PHASE = "revert_phase"
    REQUEST_CLARIFICATION = "request_clarification"
    RESPOND_CLARIFICATION = "respond_clarification"
    DECIDE_APPROVAL = "decide_approval"
    FORCE_ACCEPT = "force_accept"
    TRIGGER_RECOVERY = "trigger_recovery"
    COMPLETE_RECOVERY_RETRY = "complete_recovery_retry"
    COMPLETE_RECOVERY_SKIP = "complete_recovery_skip"
    COMPLETE_RECOVERY_ABANDON = "complete_recovery_abandon"
    COMPLETE_FAN_OUT_PARENT = "complete_fan_out_parent"
    TRANSITION_BACKWARD = "transition_backward"


class LegacyActivityDeliveryAction(StrEnum):
    COMPLETED = "activity_completed"
    VERIFIED = "activity_verified"


class LegacyActivityDeliveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    deliver: bool
    reason: str | None = None


class LegacyResumeDeliveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    apply_transition: bool
    rearm_workflow: bool
    reason: str | None = None


def decide_legacy_resume_delivery(
    facts: LegacyRunFacts, *, clarification_continuation: bool = False
) -> LegacyResumeDeliveryDecision:
    """Separate lifecycle redelivery from the coordinator's physical rearming effect."""
    if clarification_continuation:
        continuation = decide_legacy_clarification_continuation(facts)
        if not continuation.accepted:
            return LegacyResumeDeliveryDecision(
                apply_transition=False, rearm_workflow=False, reason=continuation.reason
            )
    if facts.status == RunStatus.ACTIVE:
        if not facts.executable_runner:
            return LegacyResumeDeliveryDecision(
                apply_transition=False,
                rearm_workflow=False,
                reason="active run has no executable runner",
            )
        return LegacyResumeDeliveryDecision(
            apply_transition=False,
            rearm_workflow=True,
            reason="resume transition was already accepted",
        )
    return LegacyResumeDeliveryDecision(apply_transition=True, rearm_workflow=True)


def decide_legacy_activity_delivery(
    status: RunStatus, action: LegacyActivityDeliveryAction
) -> LegacyActivityDeliveryDecision:
    """Own signal-origin delivery semantics separately from direct task actions."""
    if status == RunStatus.PAUSED:
        return LegacyActivityDeliveryDecision(
            accepted=True,
            deliver=False,
            reason=f"stale {action.value} delivery while paused",
        )
    if status in {RunStatus.ACTIVE, RunStatus.STOPPING}:
        return LegacyActivityDeliveryDecision(accepted=True, deliver=True)
    return LegacyActivityDeliveryDecision(
        accepted=False,
        deliver=False,
        reason=f"{action.value} is unavailable while run is {status.value}",
    )


class LegacyTaskRunDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    reason: str | None = None


def decide_legacy_task_run_admission(
    status: RunStatus, action: LegacyTaskRunAction
) -> LegacyTaskRunDecision:
    """Choose when a task action may run without changing the run lifecycle."""
    allowed = {
        LegacyTaskRunAction.START_ATTEMPT: {RunStatus.ACTIVE},
        LegacyTaskRunAction.EXECUTE_SCRIPT: {RunStatus.ACTIVE},
        LegacyTaskRunAction.SUBMIT_FOR_VERIFICATION: {RunStatus.ACTIVE, RunStatus.STOPPING},
        LegacyTaskRunAction.CHECK_SUBMISSION: {RunStatus.ACTIVE, RunStatus.STOPPING},
        LegacyTaskRunAction.APPLY_SUBMISSION: {RunStatus.ACTIVE, RunStatus.STOPPING},
        LegacyTaskRunAction.CHECK_VERIFICATION: {
            RunStatus.ACTIVE,
            RunStatus.STOPPING,
            RunStatus.PAUSED,
        },
        LegacyTaskRunAction.COMPLETE_VERIFICATION: {
            RunStatus.ACTIVE,
            RunStatus.STOPPING,
            RunStatus.PAUSED,
        },
        LegacyTaskRunAction.REVERT_PHASE: {RunStatus.PAUSED},
        LegacyTaskRunAction.REQUEST_CLARIFICATION: {RunStatus.ACTIVE},
        LegacyTaskRunAction.RESPOND_CLARIFICATION: {RunStatus.ACTIVE, RunStatus.PAUSED},
        LegacyTaskRunAction.DECIDE_APPROVAL: {RunStatus.ACTIVE, RunStatus.PAUSED},
        LegacyTaskRunAction.FORCE_ACCEPT: {
            RunStatus.ACTIVE,
            RunStatus.PAUSED,
            RunStatus.FAILED,
        },
        LegacyTaskRunAction.TRIGGER_RECOVERY: {
            RunStatus.ACTIVE,
            RunStatus.PAUSED,
            RunStatus.FAILED,
        },
        LegacyTaskRunAction.COMPLETE_RECOVERY_RETRY: {
            RunStatus.ACTIVE,
            RunStatus.PAUSED,
            RunStatus.FAILED,
        },
        LegacyTaskRunAction.COMPLETE_RECOVERY_SKIP: {
            RunStatus.ACTIVE,
            RunStatus.PAUSED,
            RunStatus.FAILED,
        },
        LegacyTaskRunAction.COMPLETE_RECOVERY_ABANDON: {
            RunStatus.ACTIVE,
            RunStatus.PAUSED,
            RunStatus.FAILED,
        },
        LegacyTaskRunAction.COMPLETE_FAN_OUT_PARENT: {
            RunStatus.ACTIVE,
            RunStatus.STOPPING,
        },
        LegacyTaskRunAction.TRANSITION_BACKWARD: {RunStatus.ACTIVE},
    }
    if status not in allowed[action]:
        return LegacyTaskRunDecision(
            accepted=False,
            reason=f"{action.value} is unavailable while run is {status.value}",
        )
    return LegacyTaskRunDecision(accepted=True)


class LegacyRunFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: RunStatus
    pause_reason: str | None = None
    last_error: str | None = None
    executable_runner: bool = False
    all_steps_complete: bool = False


class LegacyRunContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    now: datetime
    reason: str | None = None
    error_detail: str | None = None
    physical_stop_complete: bool = False
    user_request: bool = False
    force_accepted_failed_task: bool = False
    recovery_target_valid: bool = False
    refresh_existing: bool = False


class LegacyRunDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    new_status: RunStatus | None = None
    pause_reason: str | None = None
    last_error: str | None = None
    reason: str | None = None
    no_op: bool = False
    cleanup_terminal_effect: bool = False


class LegacyRunRequestAvailability(BaseModel):
    """Whether an operator can initiate a request flow and what input it needs."""

    model_config = ConfigDict(frozen=True)

    available: bool
    required_inputs: tuple[Literal["agent_runner"], ...] = ()
    reason: str | None = None


class LegacyNoTaskReason(str, enum.Enum):
    ALL_COMPLETE = "all_complete"
    BLOCKED_BY_GATE = "blocked_by_gate"
    PENDING_USER_ACTION = "pending_user_action"
    FAN_OUT_IN_PROGRESS = "fan_out_in_progress"
    NO_ACTIONABLE_TASKS = "no_actionable_tasks"


class LegacyRuntimeObservation(str, enum.Enum):
    """Other executor facts whose lifecycle consequences belong to policy."""

    SERVER_SHUTDOWN = "server_shutdown"
    UNEXPECTED_ERROR = "unexpected_error"
    EXECUTOR_EXITED = "executor_exited"
    EXECUTOR_STARTING = "executor_starting"
    EXECUTOR_ENTRY = "executor_entry"


class LegacyRecoveryObservation(str, enum.Enum):
    TRIGGERED = "triggered"
    RETRY_ACCEPTED = "retry_accepted"
    SKIP_ACCEPTED = "skip_accepted"
    ABANDON_ACCEPTED = "abandon_accepted"


class LegacyRuntimeDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: LegacyRunAction
    reason: str | None = None
    no_op: bool = False

    @property
    def kind(self) -> Literal["pause", "complete", "fail"]:
        if self.action == LegacyRunAction.PAUSE:
            return "pause"
        if self.action == LegacyRunAction.COMPLETE:
            return "complete"
        return "fail"

    @property
    def pause_reason(self) -> str | None:
        return self.reason if self.action == LegacyRunAction.PAUSE else None


def decide_legacy_runtime_observation(
    run: Run, observation: LegacyNoTaskReason | LegacyRuntimeObservation
) -> LegacyRuntimeDecision:
    """Map executor observations to semantic actions without runtime policy tables."""
    pause_reasons = {
        LegacyNoTaskReason.BLOCKED_BY_GATE: "awaiting_approval",
        LegacyNoTaskReason.PENDING_USER_ACTION: "awaiting_user_input",
        LegacyNoTaskReason.FAN_OUT_IN_PROGRESS: "fan_out_orphaned",
        LegacyNoTaskReason.NO_ACTIONABLE_TASKS: "no_actionable_tasks",
        LegacyRuntimeObservation.SERVER_SHUTDOWN: "server_shutdown",
        LegacyRuntimeObservation.UNEXPECTED_ERROR: "unexpected_error",
        LegacyRuntimeObservation.EXECUTOR_EXITED: "executor_exited",
        LegacyRuntimeObservation.EXECUTOR_STARTING: "executor_not_started",
    }
    if run.status != RunStatus.ACTIVE:
        return LegacyRuntimeDecision(
            action=LegacyRunAction.PAUSE,
            reason=run.pause_reason,
            no_op=True,
        )
    if observation != LegacyNoTaskReason.ALL_COMPLETE:
        return LegacyRuntimeDecision(
            action=LegacyRunAction.PAUSE,
            reason=pause_reasons[observation],
        )
    from orchestrator.workflow.engine.transitions import decide_run_completion

    completion = decide_run_completion(run)
    if completion.action is not None:
        return LegacyRuntimeDecision(action=completion.action)
    return LegacyRuntimeDecision(
        action=LegacyRunAction.PAUSE,
        reason="all_steps_complete_but_active",
    )


def decide_legacy_executor_entry(run: Run) -> LegacyRuntimeDecision | None:
    """Resume only the safety pause created for an executor awaiting startup."""
    if run.status == RunStatus.PAUSED and run.pause_reason == "executor_not_started":
        return LegacyRuntimeDecision(action=LegacyRunAction.RESUME)
    return None


def decide_legacy_recovery_consequence(
    status: RunStatus, observation: LegacyRecoveryObservation
) -> LegacyRuntimeDecision | None:
    """Choose the run consequence of one accepted task recovery fact."""
    if observation == LegacyRecoveryObservation.TRIGGERED:
        return (
            LegacyRuntimeDecision(
                action=LegacyRunAction.PAUSE,
                reason="recovery_triggered",
            )
            if status == RunStatus.ACTIVE
            else None
        )
    if observation == LegacyRecoveryObservation.RETRY_ACCEPTED:
        return (
            LegacyRuntimeDecision(
                action=LegacyRunAction.RESUME,
                reason="recovery_retry_accepted",
            )
            if status == RunStatus.PAUSED
            else None
        )
    if observation == LegacyRecoveryObservation.SKIP_ACCEPTED:
        return (
            LegacyRuntimeDecision(
                action=LegacyRunAction.RESUME,
                reason="recovery_skip_accepted",
            )
            if status == RunStatus.PAUSED
            else None
        )
    if observation == LegacyRecoveryObservation.ABANDON_ACCEPTED:
        return LegacyRuntimeDecision(
            action=LegacyRunAction.FAIL,
            reason="recovery_abandoned",
        )
    return None


def legacy_run_event_from_decision(
    run_id: str,
    facts: LegacyRunFacts,
    decision: LegacyRunDecision,
    now: datetime,
    *,
    terminal_effect_id: str | None = None,
) -> RunStatusChanged:
    """Materialize an accepted lifecycle fact for the designated owners."""
    if not decision.accepted or decision.no_op or decision.new_status is None:
        raise ValueError("only an applied legacy run decision produces a transition fact")
    return RunStatusChanged(
        timestamp=now,
        run_id=run_id,
        event_type="run_status_changed",
        old_status=facts.status,
        new_status=decision.new_status,
        pause_reason=decision.pause_reason,
        last_error=decision.last_error,
        terminal_effect_id=terminal_effect_id,
    )


class LegacyStepFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    completed: bool
    manual_gate: bool = False


class ManualGateFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: RunStatus
    pause_reason: str | None
    current_step_index: int
    steps: tuple[LegacyStepFacts, ...]
    executable_runner: bool = True


class ManualGateDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    step_index: int | None = None
    reason: str | None = None


class ManualSkipContinuationIdentity(BaseModel):
    """Stable identity for one accepted manual-gate progression obligation."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    skipped_step_id: str
    skipped_step_index: int
    accepted_progression_id: str
    expected_current_step_index: int


class ManualSkipContinuationDecision(BaseModel):
    """The sole post-skip continuation selected from accepted progression facts."""

    model_config = ConfigDict(frozen=True)

    disposition: Literal["terminal_resolution", "paused_manual_gate", "physical_rearm"]
    identity: ManualSkipContinuationIdentity
    terminal_action: LegacyRunAction | None = None


class ManualSkipContinuationFacts(BaseModel):
    """Current durable facts used to authorize delivery of a skip rearm."""

    model_config = ConfigDict(frozen=True)

    status: RunStatus
    pause_reason: str | None
    current_step_index: int
    skipped_step_id: str | None
    skipped_step_index: int | None
    skipped_step_accepted: bool
    accepted_progression_id: str | None
    executable_runner: bool


class ManualSkipDeliveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    rearm: bool
    reason: str


def decide_manual_skip_continuation_delivery(
    facts: ManualSkipContinuationFacts,
    identity: ManualSkipContinuationIdentity,
) -> ManualSkipDeliveryDecision:
    """Rearm only the exact still-current ACTIVE result of an accepted skip."""
    if facts.status != RunStatus.ACTIVE:
        return ManualSkipDeliveryDecision(rearm=False, reason="run is no longer active")
    if facts.pause_reason is not None:
        return ManualSkipDeliveryDecision(rearm=False, reason="run has a newer pause")
    if not facts.executable_runner:
        return ManualSkipDeliveryDecision(rearm=False, reason="selected runner is not executable")
    if (
        facts.skipped_step_id != identity.skipped_step_id
        or facts.skipped_step_index != identity.skipped_step_index
        or not facts.skipped_step_accepted
        or facts.current_step_index != identity.expected_current_step_index
        or facts.accepted_progression_id != identity.accepted_progression_id
    ):
        return ManualSkipDeliveryDecision(rearm=False, reason="continuation identity is stale")
    return ManualSkipDeliveryDecision(rearm=True, reason="accepted manual skip remains current")


def manual_gate_facts_from_run(run: Run, routine_config: RoutineConfig | None) -> ManualGateFacts:
    """Derive gate eligibility from the pinned routine, not a pause reason."""
    manual_config_ids: set[str] = (
        {
            step.id
            for step in routine_config.steps
            if step.condition is not None and step.condition.when == "manual"
        }
        if routine_config is not None
        else set()
    )
    return ManualGateFacts(
        status=run.status,
        pause_reason=run.pause_reason,
        current_step_index=run.current_step_index,
        executable_runner=(
            run.agent_runner_type is not None and run.agent_runner_type != AgentRunnerType.RETIRED
        ),
        steps=tuple(
            LegacyStepFacts(
                id=step.id,
                completed=step.completed,
                manual_gate=step.config_id in manual_config_ids,
            )
            for step in run.steps
        ),
    )


def decide_manual_gate_skip(facts: ManualGateFacts, step_id: str) -> ManualGateDecision:
    """Choose the single current actionable manual gate without changing input."""
    if facts.status != RunStatus.PAUSED or facts.pause_reason != "manual_gate":
        return ManualGateDecision(
            accepted=False, reason="Run must be paused at a manual gate to skip a step"
        )
    if not facts.executable_runner:
        return ManualGateDecision(accepted=False, reason="Selected agent runner is not executable")
    index = facts.current_step_index
    while index < len(facts.steps) and facts.steps[index].completed:
        index += 1
    if index >= len(facts.steps):
        return ManualGateDecision(accepted=False, reason="No more steps to process")
    if facts.steps[index].id != step_id:
        return ManualGateDecision(
            accepted=False,
            reason=f"Step {step_id} is not the current step ({facts.steps[index].id})",
        )
    if not facts.steps[index].manual_gate:
        return ManualGateDecision(accepted=False, reason="Current step is not a manual gate")
    return ManualGateDecision(accepted=True, step_index=index)


class FanOutParentDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    reason: str | None = None
    no_op: bool = False
    new_status: TaskStatus | None = None
    delegation_kind: Literal["launch", "wait", "review"]
    delegation_reason: str = ""
    delegation_stable_state: Literal["WaitingOnDelegate", "ReviewDelegateResult"] | None = None
    create_attempt: bool = False


def decide_start_fan_out_parent(
    run_status: RunStatus,
    task_status: TaskStatus,
    *,
    is_fan_out_parent: bool,
) -> FanOutParentDecision:
    """The parent can enter FAN_OUT_RUNNING only during active legacy work."""
    if not is_fan_out_parent:
        return FanOutParentDecision(
            accepted=False,
            reason="task has no fan-out parent role",
            delegation_kind="review",
            delegation_reason="task_not_fan_out_parent",
            delegation_stable_state="ReviewDelegateResult",
        )
    if run_status != RunStatus.ACTIVE:
        return FanOutParentDecision(
            accepted=False,
            reason="run is not active",
            delegation_kind="review",
            delegation_reason="run_not_active",
            delegation_stable_state="ReviewDelegateResult",
        )
    if task_status == TaskStatus.FAN_OUT_RUNNING:
        return FanOutParentDecision(
            accepted=True,
            no_op=True,
            new_status=TaskStatus.FAN_OUT_RUNNING,
            reason="parent already running",
            delegation_kind="wait",
            delegation_reason="fan_out_parent_already_running",
            delegation_stable_state="WaitingOnDelegate",
        )
    if task_status not in {TaskStatus.PENDING, TaskStatus.BUILDING}:
        return FanOutParentDecision(
            accepted=False,
            reason=f"fan-out cannot start from {task_status.value}",
            delegation_kind="review",
            delegation_reason="fan_out_parent_not_startable",
            delegation_stable_state="ReviewDelegateResult",
        )
    return FanOutParentDecision(
        accepted=True,
        new_status=TaskStatus.FAN_OUT_RUNNING,
        delegation_kind="launch",
        create_attempt=task_status == TaskStatus.PENDING,
    )


def has_fan_out_parent_role(
    routine_config: RoutineConfig | None,
    *,
    step_config_id: str,
    task_config_id: str,
    parent_task_id: str | None,
) -> bool:
    """Tie the parent role to the run's pinned routine and task identity."""
    if routine_config is None or parent_task_id is not None:
        return False
    return any(
        task.id == task_config_id and task.fan_out is not None
        for step in routine_config.steps
        if step.id == step_config_id
        for task in step.tasks
    )


class FanOutRetryDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    target_step_index: int | None = None
    reason: str | None = None


class FanOutResetFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_status: RunStatus
    parent_status: TaskStatus
    child_statuses: tuple[TaskStatus, ...]


class FanOutResetDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    parent_status: TaskStatus | None = None
    reset_child_status: TaskStatus | None = None
    reason: str | None = None


def decide_reset_fan_out_children(facts: FanOutResetFacts) -> FanOutResetDecision:
    """Accept a quiescent legacy fan-out retry from authoritative statuses."""
    if facts.run_status not in {RunStatus.ACTIVE, RunStatus.PAUSED}:
        return FanOutResetDecision(accepted=False, reason="run is not retryable")
    if facts.parent_status not in {TaskStatus.FAILED, TaskStatus.FAN_OUT_RUNNING}:
        return FanOutResetDecision(accepted=False, reason="parent is not retryable")
    if not facts.child_statuses or any(
        status not in {TaskStatus.PENDING, TaskStatus.FAILED, TaskStatus.COMPLETED}
        for status in facts.child_statuses
    ):
        return FanOutResetDecision(accepted=False, reason="children are not quiescent")
    if not any(status == TaskStatus.FAILED for status in facts.child_statuses):
        return FanOutResetDecision(accepted=False, reason="no failed child to retry")
    return FanOutResetDecision(
        accepted=True,
        parent_status=TaskStatus.FAN_OUT_RUNNING,
        reset_child_status=TaskStatus.PENDING,
    )


def legacy_fan_out_reset_event_from_decision(
    run_id: str, parent_task_id: str, decision: FanOutResetDecision
) -> FanOutChildrenReset:
    if (
        not decision.accepted
        or decision.parent_status != TaskStatus.FAN_OUT_RUNNING
        or decision.reset_child_status != TaskStatus.PENDING
    ):
        raise ValueError("fan-out reset requires an accepted reset decision")
    return FanOutChildrenReset(run_id=run_id, parent_task_id=parent_task_id)


def decide_retry_fan_out_child(
    run_status: RunStatus,
    child_status: TaskStatus,
    parent_task_id: str | None,
    step_index: int,
) -> FanOutRetryDecision:
    """Retry only a failed child in a live legacy run; derive the rewind target."""
    if run_status not in {RunStatus.ACTIVE, RunStatus.PAUSED}:
        return FanOutRetryDecision(accepted=False, reason="run is not retryable")
    if parent_task_id is None or child_status != TaskStatus.FAILED:
        return FanOutRetryDecision(accepted=False, reason="task is not a failed fan-out child")
    return FanOutRetryDecision(accepted=True, target_step_index=step_index)


def decide_legacy_run(
    facts: LegacyRunFacts,
    action: LegacyRunAction,
    context: LegacyRunContext,
) -> LegacyRunDecision:
    """Return one immutable decision without reading or mutating external state."""
    status = facts.status
    terminal = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
    requested_terminal_status = {
        LegacyRunAction.COMPLETE: RunStatus.COMPLETED,
        LegacyRunAction.FAIL: RunStatus.FAILED,
        LegacyRunAction.CANCEL: RunStatus.CANCELLED,
    }.get(action)
    if requested_terminal_status is not None and status in terminal:
        return LegacyRunDecision(
            accepted=True,
            no_op=True,
            cleanup_terminal_effect=status == requested_terminal_status,
            reason=(
                "same terminal operation was already accepted"
                if status == requested_terminal_status
                else "competing terminal operation arrived after termination"
            ),
        )
    if (
        context.user_request
        and status == RunStatus.STOPPING
        and action
        in {
            LegacyRunAction.PAUSE,
            LegacyRunAction.CANCEL,
        }
    ):
        return LegacyRunDecision(
            accepted=False,
            reason=f"cannot request {action.value} while run is stopping",
        )
    if action == LegacyRunAction.START and status == RunStatus.DRAFT:
        if not facts.executable_runner:
            return LegacyRunDecision(accepted=False, reason="no selected runner is executable")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.ACTIVE)
    if action == LegacyRunAction.STOP and status == RunStatus.ACTIVE:
        return LegacyRunDecision(accepted=True, new_status=RunStatus.STOPPING)
    if action == LegacyRunAction.RESUME and status == RunStatus.PAUSED:
        if not facts.executable_runner:
            return LegacyRunDecision(accepted=False, reason="no selected runner is executable")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.ACTIVE)
    if action == LegacyRunAction.COMPLETE and status == RunStatus.ACTIVE:
        if not facts.all_steps_complete:
            return LegacyRunDecision(accepted=False, reason="unfinished steps remain")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.COMPLETED)
    if action == LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT and status == RunStatus.FAILED:
        if not context.force_accepted_failed_task:
            return LegacyRunDecision(accepted=False, reason="no accepted failed-task override")
        if not facts.executable_runner:
            return LegacyRunDecision(accepted=False, reason="no selected runner is executable")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.ACTIVE)
    if action == LegacyRunAction.RECOVER_TO_TASK and status in {RunStatus.FAILED, RunStatus.PAUSED}:
        if not context.recovery_target_valid:
            return LegacyRunDecision(accepted=False, reason="no accepted task recovery")
        return LegacyRunDecision(
            accepted=True,
            new_status=RunStatus.PAUSED,
            pause_reason="recovered",
        )
    if action in {LegacyRunAction.PAUSE, LegacyRunAction.RUNNER_LOST}:
        if action == LegacyRunAction.PAUSE and status == RunStatus.PAUSED:
            if not context.refresh_existing:
                return LegacyRunDecision(accepted=True, no_op=True, reason="already paused")
            reason = context.reason or facts.pause_reason
            if reason == facts.pause_reason and context.error_detail == facts.last_error:
                return LegacyRunDecision(accepted=True, no_op=True, reason="pause facts unchanged")
            return LegacyRunDecision(
                accepted=True,
                new_status=RunStatus.PAUSED,
                pause_reason=reason,
                last_error=context.error_detail,
            )
        if action == LegacyRunAction.RUNNER_LOST and status != RunStatus.ACTIVE:
            return LegacyRunDecision(accepted=True, no_op=True, reason="runner loss is stale")
        if status in {RunStatus.ACTIVE, RunStatus.STOPPING}:
            if action == LegacyRunAction.PAUSE and not context.physical_stop_complete:
                return LegacyRunDecision(accepted=False, reason="physical stop is incomplete")
            return LegacyRunDecision(
                accepted=True,
                new_status=RunStatus.PAUSED,
                pause_reason=context.reason or "manual_pause",
                last_error=context.error_detail,
            )
    if action == LegacyRunAction.REFRESH_PAUSE and status == RunStatus.PAUSED:
        reason = context.reason or facts.pause_reason
        if reason == facts.pause_reason and context.error_detail == facts.last_error:
            return LegacyRunDecision(accepted=True, no_op=True, reason="pause facts unchanged")
        return LegacyRunDecision(
            accepted=True,
            new_status=RunStatus.PAUSED,
            pause_reason=reason,
            last_error=context.error_detail,
        )
    if action == LegacyRunAction.WORKTREE_SETUP_FAILED and status in {
        RunStatus.DRAFT,
        RunStatus.ACTIVE,
    }:
        return LegacyRunDecision(
            accepted=True,
            new_status=RunStatus.PAUSED,
            pause_reason="worktree_setup_failed",
            last_error=context.error_detail,
        )
    if action == LegacyRunAction.WORKTREE_RESET_FAILED and status in {
        RunStatus.ACTIVE,
        RunStatus.PAUSED,
        RunStatus.STOPPING,
    }:
        return LegacyRunDecision(
            accepted=True,
            new_status=RunStatus.PAUSED,
            pause_reason="worktree_reset_failed",
            last_error=context.error_detail,
        )
    if action in {LegacyRunAction.CANCEL, LegacyRunAction.FAIL}:
        if status in {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.STOPPING}:
            if not context.physical_stop_complete:
                return LegacyRunDecision(accepted=False, reason="physical stop is incomplete")
            return LegacyRunDecision(
                accepted=True,
                new_status=(
                    RunStatus.CANCELLED if action == LegacyRunAction.CANCEL else RunStatus.FAILED
                ),
                pause_reason=facts.pause_reason,
                last_error=(
                    context.reason
                    if action == LegacyRunAction.FAIL and context.reason
                    else facts.last_error
                ),
            )
    return LegacyRunDecision(
        accepted=False, reason=f"{action.value} from {status.value} is illegal"
    )


def decide_legacy_run_request(facts: LegacyRunFacts, action: LegacyRunAction) -> LegacyRunDecision:
    """Admit a public request; physical stop is enforced again when applying it."""
    return decide_legacy_run(
        facts,
        action,
        LegacyRunContext(now=datetime.min, physical_stop_complete=True, user_request=True),
    )


def decide_legacy_run_request_availability(
    facts: LegacyRunFacts, action: LegacyRunAction
) -> LegacyRunRequestAvailability:
    """Decide whether a user can begin a flow before supplying all request input."""
    decision = decide_legacy_run_request(facts, action)
    if decision.accepted and not decision.no_op:
        return LegacyRunRequestAvailability(available=True)
    if action == LegacyRunAction.RESUME and facts.status in {
        RunStatus.PAUSED,
        RunStatus.FAILED,
    }:
        with_selected_runner = decide_legacy_run_request(
            facts.model_copy(update={"executable_runner": True}), action
        )
        if with_selected_runner.accepted and not with_selected_runner.no_op:
            return LegacyRunRequestAvailability(
                available=True,
                required_inputs=("agent_runner",),
            )
    return LegacyRunRequestAvailability(available=False, reason=decision.reason)


def available_legacy_run_actions(
    facts: LegacyRunFacts,
    manual_gate: ManualGateFacts | None = None,
) -> tuple[str, ...]:
    """Expose user actions from the same policy predicates used at application."""
    candidates = (
        LegacyRunAction.START,
        LegacyRunAction.PAUSE,
        LegacyRunAction.RESUME,
        LegacyRunAction.CANCEL,
    )
    actions = tuple(
        action.value
        for action in candidates
        if decide_legacy_run_request_availability(facts, action).available
    )
    if (
        manual_gate is None
        or manual_gate.status != facts.status
        or manual_gate.pause_reason != facts.pause_reason
    ):
        return actions
    index = manual_gate.current_step_index
    while index < len(manual_gate.steps) and manual_gate.steps[index].completed:
        index += 1
    if (
        index < len(manual_gate.steps)
        and facts.executable_runner
        and decide_manual_gate_skip(manual_gate, manual_gate.steps[index].id).accepted
    ):
        return (*actions, "skip_manual_gate")
    return actions


def decide_legacy_clarification_continuation(facts: LegacyRunFacts) -> LegacyRunDecision:
    """Admit an answered clarification's ordered resume request.

    ACTIVE/STOPPING are legal while its preceding PAUSE is still queued. This
    request is not permission to activate: delivery rechecks pause ownership.
    """
    if facts.status == RunStatus.PAUSED and facts.pause_reason not in {
        "awaiting_user_input",
        "awaiting_clarification",
        "parent_awaiting_user_input",
        "parent_awaiting_clarification",
    }:
        return LegacyRunDecision(accepted=False, reason="clarification no longer owns the pause")
    if facts.status not in {RunStatus.ACTIVE, RunStatus.STOPPING, RunStatus.PAUSED}:
        return LegacyRunDecision(accepted=False, reason="clarification continuation is stale")
    return LegacyRunDecision(accepted=True)
