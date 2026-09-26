"""Pure decisions for the legacy run lifecycle.

The graph kernel owns graph runs. This policy accepts only legacy run facts;
callers supply an action and context, never an old/new status pair.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from orchestrator.config import RoutineConfig
from orchestrator.config.enums import RunStatus, TaskStatus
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


class LegacyRunDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    new_status: RunStatus | None = None
    pause_reason: str | None = None
    last_error: str | None = None
    reason: str | None = None
    no_op: bool = False


def legacy_run_event_from_decision(
    run_id: str,
    facts: LegacyRunFacts,
    decision: LegacyRunDecision,
    now: datetime,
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


class ManualGateDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    step_index: int | None = None
    reason: str | None = None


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
            return LegacyRunDecision(accepted=False, reason="no executable runner selected")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.ACTIVE)
    if action == LegacyRunAction.STOP and status == RunStatus.ACTIVE:
        return LegacyRunDecision(accepted=True, new_status=RunStatus.STOPPING)
    if action == LegacyRunAction.RESUME and status == RunStatus.PAUSED:
        if not facts.executable_runner:
            return LegacyRunDecision(accepted=False, reason="no executable runner selected")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.ACTIVE)
    if action == LegacyRunAction.COMPLETE and status == RunStatus.ACTIVE:
        if not facts.all_steps_complete:
            return LegacyRunDecision(accepted=False, reason="unfinished steps remain")
        return LegacyRunDecision(accepted=True, new_status=RunStatus.COMPLETED)
    if action == LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT and status == RunStatus.FAILED:
        if not context.force_accepted_failed_task:
            return LegacyRunDecision(accepted=False, reason="no accepted failed-task override")
        if not facts.executable_runner:
            return LegacyRunDecision(accepted=False, reason="no executable runner selected")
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
            return LegacyRunDecision(accepted=True, no_op=True, reason="already paused")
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
        if status in terminal:
            return LegacyRunDecision(accepted=True, no_op=True, reason="already terminal")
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
        if (decision := decide_legacy_run_request(facts, action)).accepted and not decision.no_op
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
        and decide_manual_gate_skip(manual_gate, manual_gate.steps[index].id).accepted
    ):
        return (*actions, "skip_manual_gate")
    return actions
