"""Task state machine transitions (pure functions)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, cast, Literal, Protocol
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field

from orchestrator.config.enums import ChecklistStatus, GateType, Priority, RunStatus, TaskStatus
from orchestrator.config.models import RoutineConfig, StepConfig
from orchestrator.state._utils import generate_id
from orchestrator.state.models import (
    Attempt,
    ChecklistItem,
    GradeSnapshotItem,
    Run,
    StepState,
    TaskState,
    TransitionTracker,
)
from orchestrator.workflow.engine.condition_evaluator import (
    ConditionEvaluator,
    ConditionEvalError,
    StepOutcome,
)
from orchestrator.workflow.engine.errors import GateBlockedError
from orchestrator.workflow.events import (
    RunStepBackward,
    RunStatusChanged,
    StepCompleted,
    StepSkipped,
    TaskStatusChanged,
    TaskReverted,
    WorkflowEvent,
)
from orchestrator.workflow.engine.gates import GateResult, evaluate_checklist_gate, evaluate_gate
from orchestrator.workflow.engine.grades import GradeResult, evaluate_grades
from orchestrator.workflow.legacy_policy import (
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    decide_legacy_run,
    legacy_run_event_from_decision,
)


class Clock(Protocol):
    """Protocol for injectable clock."""

    def now(self) -> datetime: ...


class EventEmitter(Protocol):
    """Protocol for injectable event emitter."""

    def emit(self, event: WorkflowEvent) -> None: ...


@dataclass
class TransitionResult:
    """Result of a state transition."""

    success: bool
    new_status: TaskStatus
    gate_result: GateResult | None = None
    grade_result: GradeResult | None = None
    error: str | None = None
    no_op: bool = False


class TaskAction(StrEnum):
    """Intent at the legacy task boundary; callers do not select a status."""

    START_BUILDING = "start_building"
    SUBMIT_FOR_VERIFICATION = "submit_for_verification"
    COMPLETE_VERIFICATION = "complete_verification"
    RECOVER = "recover"
    REQUEST_CLARIFICATION = "request_clarification"
    RESUME_CLARIFICATION = "resume_clarification"
    REQUEST_APPROVAL = "request_approval"
    APPROVE = "approve"
    REJECT = "reject"
    FORCE_ACCEPT = "force_accept"
    RECOVERY_SKIP = "recovery_skip"
    RECOVERY_ABANDON = "recovery_abandon"
    RECOVERY_RETRY = "recovery_retry"
    FAN_OUT_COMPLETE = "fan_out_complete"
    FAN_OUT_VERIFY = "fan_out_verify"
    SCRIPT_SUCCEEDED = "script_succeeded"
    SCRIPT_FAILED = "script_failed"
    REVERT_PHASE_START = "revert_phase_start"
    FAN_OUT_CHILD_SUCCEEDED = "fan_out_child_succeeded"
    FAN_OUT_CHILD_FAILED = "fan_out_child_failed"


class StepFailureDisposition(StrEnum):
    """Semantic run consequence when accepted progression finishes a failed step."""

    FAIL_RUN = "fail_run"
    PAUSE_FOR_INTERVENTION = "pause_for_intervention"


class TaskDecisionContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    now: datetime
    request_id: str | None = None
    failure_reason: str | None = None
    new_attempt_id: str | None = None
    notes: str | None = None
    fan_out_all_passed: bool | None = None
    fan_out_children_terminal: bool = False
    script_exit_code: int | None = None
    script_output: str | None = None
    child_outcome: Literal["passed", "failed"] | None = None


class TaskDelegationMetadata(BaseModel):
    """Oversight facts derived from an accepted fan-out parent transition."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["complete", "reject", "stale_command_ignored"]
    reason: str
    stable_state: Literal["AwaitingGate", "NeedsRevision", "StaleCommandIgnored"] | None = None
    new_status: TaskStatus | None = None


class TaskTransitionDecision(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    accepted: bool
    action: TaskAction | None = None
    task: TaskState
    result: TransitionResult
    reason: str | None = None
    blocking_items: tuple[str, ...] = ()
    no_op: bool = False
    delegation_metadata: TaskDelegationMetadata | None = None


class StepDecisionContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    now: datetime
    identity_seed: str
    run_config: dict[str, Any] | None = None
    artifact_conditions: dict[str, bool] | None = None
    failure_reason: str | None = None
    failure_disposition: StepFailureDisposition = StepFailureDisposition.FAIL_RUN


class StepProgressionDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    changed: bool
    run: Run
    events: tuple[WorkflowEvent, ...]
    run_action: LegacyRunAction | None = None
    run_reason: str | None = None
    run_error: str | None = None
    no_op: bool = False
    reason: str | None = None


class RunCompletionDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: LegacyRunAction | None = None
    reason: str | None = None


class ActionableTaskDecision(BaseModel):
    """One task/step-owner answer used by scheduling and direct admission."""

    model_config = ConfigDict(frozen=True)

    accepted: bool
    task_id: str | None = None
    reason: (
        Literal[
            "all_complete",
            "blocked_by_gate",
            "pending_user_action",
            "no_actionable_tasks",
            "task_not_actionable",
        ]
        | None
    ) = None
    detail: str | None = None


def current_actionable_step_index(
    current_step_index: int, completed_steps: tuple[bool, ...]
) -> int:
    """Advance a persisted cursor over accepted completed-step facts."""
    actionable = current_step_index
    while actionable < len(completed_steps) and completed_steps[actionable]:
        actionable += 1
    return actionable


def _routine_step_config(run: Run, step: StepState) -> StepConfig | None:
    if run.routine_embedded is None:
        return None
    routine = RoutineConfig.model_validate(run.routine_embedded)
    return next((item for item in routine.steps if item.id == step.config_id), None)


def decide_actionable_task(
    run: Run, requested_task_id: str | None = None
) -> ActionableTaskDecision:
    """Select or admit work using the same current-step, gate, and parent rules."""
    step_index = current_actionable_step_index(
        run.current_step_index, tuple(step.completed for step in run.steps)
    )
    if step_index >= len(run.steps):
        return ActionableTaskDecision(accepted=False, reason="all_complete")

    step = run.steps[step_index]
    if any(task.status == TaskStatus.PENDING_USER_ACTION for task in step.tasks):
        return ActionableTaskDecision(accepted=False, reason="pending_user_action")

    step_config = _routine_step_config(run, step)
    if (
        step_config is not None
        and step_config.gate is not None
        and step_config.gate.type == GateType.HUMAN_APPROVAL
    ):
        gate = evaluate_gate(step_config.gate, [], {}, step.human_approval, [])
        if not gate.passed:
            return ActionableTaskDecision(
                accepted=False,
                reason="blocked_by_gate",
                detail=gate.blocking_items[0] if gate.blocking_items else gate.message,
            )

    actionable_statuses = {
        TaskStatus.PENDING,
        TaskStatus.BUILDING,
        TaskStatus.VERIFYING,
        TaskStatus.RECOVERING,
        TaskStatus.FAN_OUT_RUNNING,
    }
    actionable = [
        task
        for task in step.tasks
        if task.parent_task_id is None and task.status in actionable_statuses
    ]
    if requested_task_id is None:
        if not actionable:
            return ActionableTaskDecision(accepted=False, reason="no_actionable_tasks")
        return ActionableTaskDecision(accepted=True, task_id=actionable[0].id)
    if any(task.id == requested_task_id for task in actionable):
        return ActionableTaskDecision(accepted=True, task_id=requested_task_id)
    return ActionableTaskDecision(
        accepted=False,
        reason="task_not_actionable",
        detail="task is not actionable in the current step",
    )


class StepRewindDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    run: Run
    event: RunStepBackward | None = None
    reason: str | None = None


class RecoverToTaskContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    now: datetime
    new_attempt_id: str = Field(min_length=1)
    additional_attempts: int = Field(default=1, ge=0)
    guidance: str | None = None
    preserve_checklist: bool = False


class RecoverToTaskDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    run: Run
    events: tuple[WorkflowEvent, ...] = ()
    restore_commit: str | None = None
    target_step_index: int | None = None
    reason: str | None = None


def decide_recover_to_task(
    run: Run, target_task_id: str, context: RecoverToTaskContext
) -> RecoverToTaskDecision:
    """Plan a task/step recovery rewind without changing the run lifecycle."""
    candidate = run.model_copy(deep=True)
    if run.status not in {RunStatus.FAILED, RunStatus.PAUSED}:
        return RecoverToTaskDecision(accepted=False, run=candidate, reason="run is not recoverable")
    ordered = [
        (step_index, copy_step, copy_task)
        for step_index, copy_step in enumerate(candidate.steps)
        for copy_task in copy_step.tasks
    ]
    target_index = next(
        (
            index
            for index, (_, _, copy_task) in enumerate(ordered)
            if copy_task.id == target_task_id
        ),
        None,
    )
    if target_index is None:
        return RecoverToTaskDecision(
            accepted=False, run=candidate, reason="target task was not found"
        )
    target_step_index, _, target = ordered[target_index]
    downstream = ordered[target_index + 1 :]
    old_statuses = {copy_task.id: copy_task.status for _, _, copy_task in ordered}
    rewind_from_step_index = max(
        [target_step_index, *(step_index for step_index, _, _ in downstream)]
    )

    restore_commit = target.attempts[0].start_commit if target.attempts else None
    if restore_commit is None:
        for _, _, preceding in reversed(ordered[:target_index]):
            restore_commit = next(
                (
                    attempt.end_commit
                    for attempt in reversed(preceding.attempts)
                    if attempt.end_commit
                ),
                None,
            )
            if restore_commit is not None:
                break

    target.max_attempts += context.additional_attempts
    target.status = TaskStatus.BUILDING
    target.pending_action_type = None
    target.pending_clarification_id = None
    if context.guidance and target.attempts:
        previous = target.attempts[-1]
        note = f"\n\n## Human Guidance\n{context.guidance}"
        previous.verifier_comment = (
            previous.verifier_comment + note if previous.verifier_comment else note.strip()
        )
    next_number = len(target.attempts) + 1
    target.current_attempt = next_number
    target.attempts.append(
        Attempt(id=context.new_attempt_id, attempt_num=next_number, started_at=context.now)
    )

    for _, _, copy_task in downstream:
        copy_task.status = TaskStatus.PENDING
        copy_task.pending_action_type = None
        copy_task.pending_clarification_id = None
        copy_task.current_attempt = 0
        copy_task.attempts = []
        for item in copy_task.checklist:
            item.grade = None
            item.grade_reason = None
            if not context.preserve_checklist:
                item.status = ChecklistStatus.OPEN
                item.note = None
    affected_step_ids = {
        candidate.steps[index].id for index in range(target_step_index, rewind_from_step_index + 1)
    }
    for copy_step in candidate.steps:
        if copy_step.id in affected_step_ids:
            copy_step.completed = False
    candidate.current_step_index = target_step_index

    events: list[WorkflowEvent] = [
        RunStepBackward(
            timestamp=context.now,
            run_id=run.id,
            event_type="run_step_backward",
            from_step_index=rewind_from_step_index,
            to_step_index=target_step_index,
            reason="recovered",
        )
    ]
    for _, _, copy_task in ordered[target_index:]:
        events.append(
            TaskReverted(
                timestamp=context.now,
                run_id=run.id,
                event_type="task_reverted",
                task_id=copy_task.id,
                reverted_from_status=old_statuses[copy_task.id],
                task_snapshot=copy_task.model_dump(mode="json"),
            )
        )
    return RecoverToTaskDecision(
        accepted=True,
        run=candidate,
        events=tuple(events),
        restore_commit=restore_commit,
        target_step_index=target_step_index,
    )


def decide_step_rewind(
    run: Run, target_step_index: int, reason: str | None, now: datetime
) -> StepRewindDecision:
    """Choose a backward step transition and its accepted replay fact."""
    candidate = run.model_copy(deep=True)
    if run.status in {RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED}:
        return StepRewindDecision(
            accepted=False, run=candidate, reason="terminal run cannot rewind"
        )
    if target_step_index < 0 or target_step_index >= len(run.steps):
        return StepRewindDecision(
            accepted=False, run=candidate, reason="target step is out of bounds"
        )
    if target_step_index >= run.current_step_index:
        return StepRewindDecision(
            accepted=False, run=candidate, reason="target must be before current step"
        )
    from_step_index = run.current_step_index
    for index in range(target_step_index, from_step_index + 1):
        rewound_step = candidate.steps[index]
        rewound_step.completed = False
        for rewound_task in rewound_step.tasks:
            if rewound_task.status != TaskStatus.COMPLETED:
                rewound_task.status = TaskStatus.PENDING
    candidate.current_step_index = target_step_index
    return StepRewindDecision(
        accepted=True,
        run=candidate,
        event=RunStepBackward(
            timestamp=now,
            run_id=run.id,
            event_type="run_step_backward",
            from_step_index=from_step_index,
            to_step_index=target_step_index,
            reason=reason,
        ),
    )


def decide_run_completion(run: Run) -> RunCompletionDecision:
    """Choose a semantic terminal intent from accepted task and step facts."""
    if run.status != RunStatus.ACTIVE:
        return RunCompletionDecision(reason="run is not active")
    if not run.steps:
        return RunCompletionDecision(reason="run has no steps")
    if any(step.completed and step_has_failure(step) for step in run.steps):
        return RunCompletionDecision(action=LegacyRunAction.FAIL)
    if not all(step.completed for step in run.steps):
        return RunCompletionDecision(reason="steps remain incomplete")
    if any(
        task.status == TaskStatus.FAILED
        for step in run.steps
        if not step.skipped
        for task in step.tasks
    ):
        return RunCompletionDecision(action=LegacyRunAction.FAIL)
    if any(
        task.status != TaskStatus.COMPLETED
        for step in run.steps
        if not step.skipped
        for task in step.tasks
        if task.parent_task_id is None
    ):
        return RunCompletionDecision(reason="required tasks remain incomplete")
    return RunCompletionDecision(action=LegacyRunAction.COMPLETE)


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _CollectingEmitter:
    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def emit(self, event: WorkflowEvent) -> None:
        self.events.append(event)


def decide_step_progression(
    run: Run,
    routine_config: RoutineConfig | None,
    context: StepDecisionContext,
) -> StepProgressionDecision:
    """Decide progression on a copy with explicit time, identity and file facts."""
    candidate = run.model_copy(deep=True)
    emitter = _CollectingEmitter()
    serial = 0

    def next_id() -> str:
        nonlocal serial
        serial += 1
        return str(uuid5(NAMESPACE_URL, f"{context.identity_seed}:{serial}"))

    changed = _progress_step_copy(
        candidate,
        routine_config,
        clock=_FixedClock(context.now),
        emitter=emitter,
        run_config=context.run_config,
        identity_factory=next_id,
        artifact_conditions=context.artifact_conditions or {},
    )
    status_events = tuple(event for event in emitter.events if isinstance(event, RunStatusChanged))
    failed_step = any(step.completed and step_has_failure(step) for step in candidate.steps)
    failed_step_action = (
        LegacyRunAction.PAUSE
        if context.failure_disposition == StepFailureDisposition.PAUSE_FOR_INTERVENTION
        else LegacyRunAction.FAIL
    )
    run_action = (
        LegacyRunAction.PAUSE if status_events else failed_step_action if failed_step else None
    )
    run_reason = (
        status_events[-1].pause_reason
        if status_events
        else context.failure_reason or "task_failed"
        if failed_step
        else None
    )
    run_error = status_events[-1].last_error if status_events else None
    if status_events:
        candidate.status = run.status
        candidate.pause_reason = run.pause_reason
        candidate.last_error = run.last_error
    return StepProgressionDecision(
        changed=changed,
        run=candidate,
        events=tuple(event for event in emitter.events if not isinstance(event, RunStatusChanged)),
        run_action=run_action,
        run_reason=run_reason,
        run_error=run_error,
        no_op=not changed and not emitter.events,
        reason="current step is not ready to advance"
        if not changed and not emitter.events
        else None,
    )


def _new_attempt(number: int, now: datetime, attempt_id: str | None) -> Attempt:
    if attempt_id is not None:
        return Attempt(id=attempt_id, attempt_num=number, started_at=now)
    return Attempt(attempt_num=number, started_at=now)


def _resolve_recovery_copy(
    candidate: TaskState, action: TaskAction, context: TaskDecisionContext
) -> TransitionResult:
    if candidate.status != TaskStatus.RECOVERING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot resolve recovery from {candidate.status.value}",
        )
    if context.notes is None:
        return TransitionResult(
            success=False, new_status=candidate.status, error="recovery notes are required"
        )
    skipped = action == TaskAction.RECOVERY_SKIP
    candidate.status = TaskStatus.COMPLETED if skipped else TaskStatus.FAILED
    if candidate.attempts:
        attempt = candidate.attempts[-1]
        attempt.outcome = "skipped" if skipped else "failed"
        attempt.verifier_comment = context.notes
        attempt.completed_at = context.now
    return TransitionResult(success=True, new_status=candidate.status)


def _complete_fan_out_copy(
    candidate: TaskState, context: TaskDecisionContext, *, to_verifying: bool = False
) -> TransitionResult:
    if context.fan_out_all_passed is None or not context.fan_out_children_terminal:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="terminal child results are required",
        )
    if to_verifying and not context.fan_out_all_passed:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="verification requires successful children",
        )
    if to_verifying and not candidate.has_verification:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="parent has no verification phase",
        )
    if context.fan_out_all_passed and candidate.has_verification and not to_verifying:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="parent requires verification",
        )
    target_status = (
        TaskStatus.VERIFYING
        if to_verifying
        else TaskStatus.COMPLETED
        if context.fan_out_all_passed
        else TaskStatus.FAILED
    )
    if candidate.status == target_status:
        return TransitionResult(success=True, new_status=target_status, no_op=True)
    if candidate.status != TaskStatus.FAN_OUT_RUNNING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot complete fan-out from {candidate.status.value}",
        )
    candidate.status = target_status
    return TransitionResult(success=True, new_status=candidate.status)


def _apply_script_result_copy(
    candidate: TaskState, action: TaskAction, context: TaskDecisionContext
) -> TransitionResult:
    if candidate.status != TaskStatus.BUILDING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot apply script result from {candidate.status.value}",
        )
    exit_code = context.script_exit_code
    success = action == TaskAction.SCRIPT_SUCCEEDED
    if exit_code is None or (exit_code == 0) != success:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="script exit evidence does not match requested action",
        )
    candidate.status = TaskStatus.COMPLETED if success else TaskStatus.FAILED
    if candidate.attempts:
        attempt = candidate.attempts[-1]
        attempt.agent_output = context.script_output
        attempt.outcome = "passed" if success else "failed"
        attempt.completed_at = context.now
        if not success:
            attempt.error = f"Script exited with code {exit_code}"
    return TransitionResult(success=True, new_status=candidate.status)


def _revert_phase_start_copy(
    candidate: TaskState, context: TaskDecisionContext
) -> TransitionResult:
    if context.new_attempt_id is None:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="new attempt ID is required",
        )
    if candidate.status not in {TaskStatus.BUILDING, TaskStatus.VERIFYING}:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot revert phase from {candidate.status.value}",
        )
    if candidate.attempts:
        previous = candidate.attempts[-1]
        previous.completed_at = context.now
        previous.outcome = "reverted"
    if candidate.status == TaskStatus.BUILDING:
        for item in candidate.checklist:
            item.status = ChecklistStatus.OPEN
            item.note = None
        next_number = len(candidate.attempts) + 1
    else:
        for item in candidate.checklist:
            item.grade = None
            item.grade_reason = None
        next_number = candidate.current_attempt + 1
    next_attempt = Attempt(
        id=context.new_attempt_id,
        attempt_num=next_number,
        started_at=context.now,
    )
    if candidate.status == TaskStatus.BUILDING and candidate.attempts:
        next_attempt.start_commit = candidate.attempts[-1].start_commit
    candidate.attempts.append(next_attempt)
    candidate.current_attempt = next_number
    return TransitionResult(success=True, new_status=candidate.status)


def _finish_fan_out_child_copy(
    candidate: TaskState, action: TaskAction, context: TaskDecisionContext
) -> TransitionResult:
    if (
        candidate.parent_task_id is None
        or candidate.status != TaskStatus.BUILDING
        or not candidate.attempts
    ):
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error="Only a building fan-out child with an attempt can finish",
        )
    succeeded = action == TaskAction.FAN_OUT_CHILD_SUCCEEDED
    required_outcome = "passed" if succeeded else "failed"
    if context.child_outcome != required_outcome:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Child {required_outcome} outcome evidence is required",
        )
    candidate.status = TaskStatus.COMPLETED if succeeded else TaskStatus.FAILED
    if candidate.attempts:
        attempt = candidate.attempts[-1]
        attempt.outcome = required_outcome
        if attempt.completed_at is None:
            attempt.completed_at = context.now
        if not succeeded and context.failure_reason is not None:
            attempt.error = context.failure_reason
    return TransitionResult(success=True, new_status=candidate.status)


def decide_task_transition(
    task: TaskState,
    action: TaskAction,
    context: TaskDecisionContext,
) -> TaskTransitionDecision:
    """Evaluate a semantic task action on a deep copy, leaving input unchanged.

    The application coordinator persists only an accepted result. Historical
    ``transition_*`` adapters below remain for in-memory callers and tests;
    these functions contain the rule implementations used by this policy.
    """
    candidate = task.model_copy(deep=True)
    if (
        action
        in {
            TaskAction.START_BUILDING,
            TaskAction.RECOVERY_RETRY,
            TaskAction.COMPLETE_VERIFICATION,
            TaskAction.REJECT,
            TaskAction.REVERT_PHASE_START,
        }
        and context.new_attempt_id is None
    ):
        reason = "new attempt ID is required"
        return TaskTransitionDecision(
            accepted=False,
            task=candidate,
            result=TransitionResult(False, task.status, error=reason),
            reason=reason,
        )
    try:
        if action == TaskAction.START_BUILDING:
            result = _transition_to_building_copy(candidate, context.now, context.new_attempt_id)
        elif action == TaskAction.RECOVERY_RETRY:
            if candidate.status != TaskStatus.RECOVERING:
                result = TransitionResult(
                    success=False,
                    new_status=candidate.status,
                    error=f"Cannot retry recovery from {candidate.status.value}",
                )
            else:
                result = _transition_to_building_copy(
                    candidate, context.now, context.new_attempt_id
                )
        elif action == TaskAction.SUBMIT_FOR_VERIFICATION:
            result = _transition_to_verifying_copy(candidate)
        elif action == TaskAction.COMPLETE_VERIFICATION:
            result = _transition_after_verification_copy(
                candidate, context.now, context.new_attempt_id
            )
        elif action == TaskAction.RECOVER:
            if context.failure_reason is None:
                return TaskTransitionDecision(
                    accepted=False,
                    task=candidate,
                    result=TransitionResult(
                        False, task.status, error="recovery reason is required"
                    ),
                    reason="recovery reason is required",
                )
            result = _transition_to_recovering_copy(candidate, context.failure_reason)
        elif action == TaskAction.REQUEST_CLARIFICATION:
            if context.request_id is None:
                return TaskTransitionDecision(
                    accepted=False,
                    task=candidate,
                    result=TransitionResult(
                        False, task.status, error="clarification ID is required"
                    ),
                    reason="clarification ID is required",
                )
            result = _transition_to_pending_clarification_copy(candidate, context.request_id)
        elif action == TaskAction.RESUME_CLARIFICATION:
            result = _transition_from_clarification_copy(candidate)
        elif action == TaskAction.REQUEST_APPROVAL:
            result = _transition_to_pending_approval_copy(candidate)
        elif action == TaskAction.APPROVE:
            result = _transition_from_approval_copy(candidate, approved=True, now=context.now)
        elif action == TaskAction.REJECT:
            result = _transition_from_approval_copy(
                candidate, approved=False, now=context.now, new_attempt_id=context.new_attempt_id
            )
        elif action in {TaskAction.RECOVERY_SKIP, TaskAction.RECOVERY_ABANDON}:
            result = _resolve_recovery_copy(candidate, action, context)
        elif action == TaskAction.FAN_OUT_COMPLETE:
            result = _complete_fan_out_copy(candidate, context)
        elif action == TaskAction.FAN_OUT_VERIFY:
            result = _complete_fan_out_copy(candidate, context, to_verifying=True)
        elif action in {TaskAction.SCRIPT_SUCCEEDED, TaskAction.SCRIPT_FAILED}:
            result = _apply_script_result_copy(candidate, action, context)
        elif action == TaskAction.REVERT_PHASE_START:
            result = _revert_phase_start_copy(candidate, context)
        elif action in {TaskAction.FAN_OUT_CHILD_SUCCEEDED, TaskAction.FAN_OUT_CHILD_FAILED}:
            result = _finish_fan_out_child_copy(candidate, action, context)
        elif action == TaskAction.FORCE_ACCEPT:
            result = _transition_force_accept_copy(candidate, context.now)
        else:
            return TaskTransitionDecision(
                accepted=False,
                task=candidate,
                result=TransitionResult(
                    False, task.status, error=f"Unsupported task action: {action.value}"
                ),
                reason=f"Unsupported task action: {action.value}",
            )
    except GateBlockedError as exc:
        return TaskTransitionDecision(
            accepted=False,
            task=candidate,
            result=TransitionResult(False, task.status, error=str(exc)),
            reason=str(exc),
            blocking_items=tuple(exc.blocking_items),
        )
    return TaskTransitionDecision(
        accepted=result.success,
        action=action,
        task=candidate,
        result=result,
        reason=result.error if not result.success else None,
        no_op=result.no_op,
        delegation_metadata=(
            _fan_out_delegation_decision(candidate, result)
            if result.success and action in {TaskAction.FAN_OUT_COMPLETE, TaskAction.FAN_OUT_VERIFY}
            else None
        ),
    )


def _fan_out_delegation_decision(
    task: TaskState, result: TransitionResult
) -> TaskDelegationMetadata:
    """Describe oversight from the accepted parent lifecycle decision."""
    if result.no_op:
        return TaskDelegationMetadata(
            kind="stale_command_ignored",
            reason="fan_out_parent_already_completed",
            stable_state="StaleCommandIgnored",
        )
    if task.status == TaskStatus.FAILED:
        return TaskDelegationMetadata(
            kind="reject",
            reason="fan_out_child_failed",
            stable_state="NeedsRevision",
            new_status=task.status,
        )
    if task.status == TaskStatus.VERIFYING:
        return TaskDelegationMetadata(
            kind="complete",
            reason="fan_out_parent_needs_verification",
            stable_state="AwaitingGate",
            new_status=task.status,
        )
    return TaskDelegationMetadata(
        kind="complete",
        reason="fan_out_children_complete",
        new_status=task.status,
    )


def legacy_task_event_from_decision(
    run_id: str,
    before: TaskState,
    decision: TaskTransitionDecision,
    now: datetime,
    *,
    start_commit: str | None = None,
    end_commit: str | None = None,
    current_attempt: int | None = None,
    attempt_snapshots: list[dict[str, Any]] | None = None,
) -> TaskStatusChanged:
    """Encode one accepted task decision as its replayable status fact."""
    if (
        not decision.accepted
        or decision.no_op
        or before.id != decision.task.id
        or decision.result.new_status != decision.task.status
    ):
        raise ValueError("Task event requires an accepted decision for this task")
    return TaskStatusChanged(
        timestamp=now,
        run_id=run_id,
        event_type="task_status_changed",
        task_id=before.id,
        old_status=before.status,
        new_status=decision.task.status,
        start_commit=start_commit,
        end_commit=end_commit,
        current_attempt=current_attempt,
        attempt_snapshots=attempt_snapshots or [],
    )


def task_reverted_event_from_decision(
    run_id: str,
    before: TaskState,
    decision: TaskTransitionDecision,
    now: datetime,
) -> TaskReverted:
    """Encode an accepted phase-start rewind as its replayable snapshot fact."""
    if (
        not decision.accepted
        or decision.no_op
        or decision.action != TaskAction.REVERT_PHASE_START
        or before.id != decision.task.id
        or before.status != decision.task.status
        or len(decision.task.attempts) != len(before.attempts) + 1
    ):
        raise ValueError("Task revert event requires an accepted phase-start decision")
    return TaskReverted(
        run_id=run_id,
        task_id=before.id,
        timestamp=now,
        reverted_from_status=before.status,
        task_snapshot=decision.task.model_dump(mode="json"),
    )


def _transition_to_building_copy(
    candidate: TaskState, now: datetime, new_attempt_id: str | None = None
) -> TransitionResult:
    """Start building (from PENDING, BUILDING for pre-gate revision, VERIFYING for revision, RECOVERING, or PENDING_USER_ACTION).

    Creates a new Attempt and sets status to BUILDING.
    """
    if candidate.status not in (
        TaskStatus.PENDING,
        TaskStatus.BUILDING,
        TaskStatus.VERIFYING,
        TaskStatus.PENDING_USER_ACTION,
        TaskStatus.RECOVERING,
    ):
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot start building from {candidate.status.value}",
        )

    attempt_num = len(candidate.attempts) + 1
    candidate.attempts.append(_new_attempt(attempt_num, now, new_attempt_id))
    candidate.current_attempt = attempt_num
    candidate.status = TaskStatus.BUILDING
    return TransitionResult(success=True, new_status=TaskStatus.BUILDING)


def _transition_to_verifying_copy(candidate: TaskState) -> TransitionResult:
    """Move to verification from BUILDING (requires checklist gate pass).

    Raises:
        GateBlockedError: If the checklist gate does not pass.
    """
    if candidate.status != TaskStatus.BUILDING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot verify from {candidate.status.value}",
        )

    gate_result = evaluate_checklist_gate(candidate.checklist)
    if not gate_result.passed:
        raise GateBlockedError("checklist", gate_result.blocking_items)

    candidate.pending_action_type = None
    candidate.pending_clarification_id = None
    candidate.status = TaskStatus.VERIFYING
    return TransitionResult(success=True, new_status=TaskStatus.VERIFYING, gate_result=gate_result)


def _transition_to_recovering_copy(candidate: TaskState, failure_reason: str) -> TransitionResult:
    """Transition to RECOVERING state for recovery agent intervention.

    Valid from: VERIFYING (when validation scripts crash or max attempts exceeded).
    Stores the failure reason in the current attempt's verifier_comment.
    """
    if candidate.status != TaskStatus.VERIFYING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot recover from {candidate.status.value}",
        )

    candidate.status = TaskStatus.RECOVERING
    if candidate.attempts:
        candidate.attempts[-1].verifier_comment = failure_reason
    return TransitionResult(success=True, new_status=TaskStatus.RECOVERING)


def _transition_to_pending_clarification_copy(
    candidate: TaskState,
    request_id: str,
) -> TransitionResult:
    """Transition to PENDING_USER_ACTION for clarification.

    Valid from: BUILDING
    """
    if candidate.status != TaskStatus.BUILDING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot request clarification from {candidate.status.value}",
        )

    candidate.status = TaskStatus.PENDING_USER_ACTION
    candidate.pending_action_type = "clarification"
    candidate.pending_clarification_id = request_id
    return TransitionResult(success=True, new_status=TaskStatus.PENDING_USER_ACTION)


def _transition_from_clarification_copy(
    candidate: TaskState,
) -> TransitionResult:
    """Resume from clarification - back to BUILDING.

    Valid from: PENDING_USER_ACTION (clarification)
    """
    if candidate.status != TaskStatus.PENDING_USER_ACTION:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot resume from {candidate.status.value}",
        )
    if candidate.pending_action_type != "clarification":
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Not a clarification action: {candidate.pending_action_type}",
        )

    candidate.status = TaskStatus.BUILDING
    candidate.pending_action_type = None
    candidate.pending_clarification_id = None
    return TransitionResult(success=True, new_status=TaskStatus.BUILDING)


def _transition_to_pending_approval_copy(
    candidate: TaskState,
) -> TransitionResult:
    """Transition to PENDING_USER_ACTION for approval.

    Valid from: VERIFYING (after auto_verify passes)
    """
    if candidate.status != TaskStatus.VERIFYING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot await approval from {candidate.status.value}",
        )

    candidate.status = TaskStatus.PENDING_USER_ACTION
    candidate.pending_action_type = "approval"
    return TransitionResult(success=True, new_status=TaskStatus.PENDING_USER_ACTION)


def _transition_from_approval_copy(
    candidate: TaskState,
    approved: bool,
    now: datetime,
    new_attempt_id: str | None = None,
) -> TransitionResult:
    """Complete approval - to COMPLETED or back to BUILDING.

    Valid from: PENDING_USER_ACTION (approval)
    """
    if candidate.status != TaskStatus.PENDING_USER_ACTION:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot complete approval from {candidate.status.value}",
        )
    if candidate.pending_action_type != "approval":
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Not an approval action: {candidate.pending_action_type}",
        )

    candidate.pending_action_type = None

    if approved:
        candidate.status = TaskStatus.COMPLETED
        if candidate.attempts:
            candidate.attempts[-1].completed_at = now
            candidate.attempts[-1].outcome = "passed"
        return TransitionResult(success=True, new_status=TaskStatus.COMPLETED)
    else:
        # Rejection - back to building for revision
        if candidate.current_attempt >= candidate.max_attempts:
            candidate.status = TaskStatus.FAILED
            if candidate.attempts:
                candidate.attempts[-1].completed_at = now
                candidate.attempts[-1].outcome = "failed"
            return TransitionResult(
                success=True,
                new_status=TaskStatus.FAILED,
                error=f"Max attempts ({candidate.max_attempts}) reached",
            )

        # Start new attempt - clear stale builder notes
        for item in candidate.checklist:
            item.note = None
        new_attempt_num = candidate.current_attempt + 1
        candidate.attempts.append(_new_attempt(new_attempt_num, now, new_attempt_id))
        candidate.current_attempt = new_attempt_num
        candidate.status = TaskStatus.BUILDING
        return TransitionResult(success=True, new_status=TaskStatus.BUILDING)


def _transition_after_verification_copy(
    candidate: TaskState, now: datetime, new_attempt_id: str | None = None
) -> TransitionResult:
    """Complete verification - to COMPLETED, revision (BUILDING), or FAILED."""
    if candidate.status != TaskStatus.VERIFYING:
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot complete verification from {candidate.status.value}",
        )

    # If a verifier has started grading (at least one grade exists), block
    # premature submission when not all CRITICAL/EXPECTED items are graded.
    # This prevents the task from transitioning to FAILED due to ungraded
    # items when the verifier agent submits before finishing all grades.
    # When NO grades exist at all (auto-complete path), skip this check.
    has_any_grade = any(item.grade is not None for item in candidate.checklist)
    if has_any_grade:
        ungraded = [
            item.req_id
            for item in candidate.checklist
            if item.grade is None and item.priority in (Priority.CRITICAL, Priority.EXPECTED)
        ]
        if ungraded:
            return TransitionResult(
                success=False,
                new_status=candidate.status,
                error=(
                    f"Cannot complete verification: {len(ungraded)} requirement(s) "
                    f"not yet graded ({', '.join(ungraded)}). "
                    f"Grade all CRITICAL and EXPECTED requirements before submitting."
                ),
            )

    # Auto-complete path: when no verifier rubric ran (no grades exist at all),
    # auto-grade checklist items based on their self-reported status.
    # Items marked "done" by the builder get grade "A"; items still "open" or
    # "blocked" stay ungraded so evaluate_grades correctly fails them.
    # Block this path entirely when no verification was configured on the task.
    has_any_grade = any(item.grade is not None for item in candidate.checklist)
    if not has_any_grade:
        if not candidate.has_verification:
            return TransitionResult(
                success=False,
                new_status=candidate.status,
                error=(
                    "Cannot auto-complete: task has no verification configured "
                    "(no auto_verify items and no verifier rubric). "
                    "Add auto_verify items or a verifier rubric to the task config."
                ),
            )
        for item in candidate.checklist:
            if item.status == ChecklistStatus.DONE:
                item.grade = "A"
                item.grade_reason = "Auto-graded (builder self-reported done, no verifier rubric)"
            elif item.status == ChecklistStatus.NOT_APPLICABLE:
                item.grade = "A"
                item.grade_reason = "Marked not applicable by builder"

    grade_result = evaluate_grades(candidate.checklist)

    # Snapshot checklist grades and builder notes into the current attempt
    if candidate.attempts:
        candidate.attempts[-1].grade_snapshot = [
            GradeSnapshotItem(
                req_id=item.req_id,
                grade=item.grade,
                grade_reason=item.grade_reason,
                note=item.note,
            )
            for item in candidate.checklist
        ]

    # Mark current attempt complete
    if candidate.attempts:
        candidate.attempts[-1].completed_at = now
        candidate.attempts[-1].outcome = "passed" if grade_result.passed else "revision_needed"

    # Synthesize verifier_comment from grade results so builder gets feedback on retry.
    # Only populate if not already set (e.g. by auto-verify or recovery agent).
    if (
        not grade_result.passed
        and candidate.attempts
        and not candidate.attempts[-1].verifier_comment
    ):
        lines: list[str] = []
        if grade_result.failing_items:
            lines.append("The following requirements did not meet the grade threshold:")
            for item in grade_result.failing_items:
                lines.append(f"  - {item}")
        if grade_result.revision_guidance:
            lines.append("")
            lines.append("Verifier feedback:")
            for g in grade_result.revision_guidance:
                lines.append(f"  - {g}")
        if lines:
            candidate.attempts[-1].verifier_comment = "\n".join(lines)

    if grade_result.passed:
        candidate.pending_action_type = None
        candidate.pending_clarification_id = None
        candidate.status = TaskStatus.COMPLETED
        return TransitionResult(
            success=True, new_status=TaskStatus.COMPLETED, grade_result=grade_result
        )

    # Check retry limit
    if candidate.current_attempt >= candidate.max_attempts:
        candidate.pending_action_type = None
        candidate.pending_clarification_id = None
        candidate.status = TaskStatus.FAILED
        if candidate.attempts:
            candidate.attempts[-1].outcome = "failed"
        return TransitionResult(
            success=True,
            new_status=TaskStatus.FAILED,
            grade_result=grade_result,
            error=f"Max attempts ({candidate.max_attempts}) reached",
        )

    # Start revision - clear stale builder notes and create new attempt
    for item in candidate.checklist:
        item.note = None
    new_attempt_num = candidate.current_attempt + 1
    candidate.attempts.append(_new_attempt(new_attempt_num, now, new_attempt_id))
    candidate.current_attempt = new_attempt_num
    candidate.status = TaskStatus.BUILDING
    return TransitionResult(success=True, new_status=TaskStatus.BUILDING, grade_result=grade_result)


def _transition_force_accept_copy(candidate: TaskState, now: datetime) -> TransitionResult:
    """Force-accept a task, overriding failed verification.

    Valid from: FAILED, BUILDING, VERIFYING.
    Transitions directly to COMPLETED regardless of grades.
    """
    if candidate.status not in (TaskStatus.FAILED, TaskStatus.BUILDING, TaskStatus.VERIFYING):
        return TransitionResult(
            success=False,
            new_status=candidate.status,
            error=f"Cannot force-accept from {candidate.status.value}",
        )

    candidate.pending_action_type = None
    candidate.pending_clarification_id = None
    candidate.status = TaskStatus.COMPLETED
    if candidate.attempts:
        last = candidate.attempts[-1]
        if last.completed_at is None:
            last.completed_at = now
        last.outcome = "passed"
    return TransitionResult(success=True, new_status=TaskStatus.COMPLETED)


def _apply_task_decision_to_legacy_object(
    task: TaskState, action: TaskAction, context: TaskDecisionContext
) -> TransitionResult:
    """Adapt a pure decision for older in-memory callers of this module."""
    decision = decide_task_transition(task, action, context)
    if decision.blocking_items and action == TaskAction.SUBMIT_FOR_VERIFICATION:
        raise GateBlockedError("checklist", list(decision.blocking_items))
    if decision.accepted:
        task.status = decision.task.status
        task.current_attempt = decision.task.current_attempt
        task.attempts = decision.task.attempts
        task.checklist = decision.task.checklist
        task.pending_action_type = decision.task.pending_action_type
        task.pending_clarification_id = decision.task.pending_clarification_id
    return decision.result


def transition_to_building(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.START_BUILDING,
        TaskDecisionContext(now=now, new_attempt_id=generate_id()),
    )


def transition_to_verifying(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.SUBMIT_FOR_VERIFICATION, TaskDecisionContext(now=datetime.min)
    )


def transition_to_recovering(task: TaskState, failure_reason: str) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.RECOVER,
        TaskDecisionContext(now=datetime.min, failure_reason=failure_reason),
    )


def transition_to_pending_clarification(task: TaskState, request_id: str) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.REQUEST_CLARIFICATION,
        TaskDecisionContext(now=datetime.min, request_id=request_id),
    )


def transition_from_clarification(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.RESUME_CLARIFICATION, TaskDecisionContext(now=datetime.min)
    )


def transition_to_pending_approval(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.REQUEST_APPROVAL, TaskDecisionContext(now=datetime.min)
    )


def transition_from_approval(task: TaskState, approved: bool, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.APPROVE if approved else TaskAction.REJECT,
        TaskDecisionContext(now=now, new_attempt_id=generate_id() if not approved else None),
    )


def transition_after_verification(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=now, new_attempt_id=generate_id()),
    )


def transition_force_accept(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.FORCE_ACCEPT, TaskDecisionContext(now=now)
    )


# --- Step and Run completion (pure functions) ---

_TERMINAL_TASK_STATUSES = {TaskStatus.COMPLETED, TaskStatus.FAILED}


def is_step_complete(step: StepState) -> bool:
    """A step is complete when every non-child task has reached a terminal status.

    Child tasks (parent_task_id set) are managed by the fan-out executor and
    contribute to their parent's state, not directly to step completion.
    FAN_OUT_RUNNING is non-terminal (parent still executing children).
    """
    if not step.tasks:
        return True
    top_level = [t for t in step.tasks if t.parent_task_id is None]
    if not top_level:
        return True
    return all(t.status in _TERMINAL_TASK_STATUSES for t in top_level)


def step_has_failure(step: StepState) -> bool:
    """Return True if any non-child task in the step has FAILED status."""
    return any(t.status == TaskStatus.FAILED for t in step.tasks if t.parent_task_id is None)


def _step_checklist(step: StepState) -> list[ChecklistItem]:
    return [item for task in step.tasks if task.parent_task_id is None for item in task.checklist]


def _find_step_index(run: Run, target_step_id: str) -> int | None:
    for index, step in enumerate(run.steps):
        if step.config_id == target_step_id or step.id == target_step_id:
            return index
    return None


def _reset_step_for_loop(candidate_step: StepState) -> None:
    candidate_step.completed = False
    candidate_step.skipped = False
    candidate_step.skip_reason = None
    candidate_step.human_approval = None
    for task in candidate_step.tasks:
        if task.parent_task_id is not None:
            continue
        task.status = TaskStatus.PENDING
        task.pending_action_type = None
        task.pending_clarification_id = None
        task.attempts = []
        task.current_attempt = 0
        for item in task.checklist:
            item.status = ChecklistStatus.OPEN
            item.note = None
            item.grade = None
            item.grade_reason = None


def _pause_for_transition_error(
    candidate: Run,
    *,
    reason: str,
    message: str,
    clock: Clock | None,
    emitter: EventEmitter | None,
) -> None:
    _pause_for_progression(candidate, reason, message, clock, emitter)


def _pause_for_progression(
    candidate: Run,
    reason: str,
    error: str | None,
    clock: Clock | None,
    emitter: EventEmitter | None,
) -> None:
    """Apply a planned gate pause on the policy copy and record its fact."""
    now = clock.now() if clock is not None else datetime.min
    facts = LegacyRunFacts(
        status=candidate.status,
        pause_reason=candidate.pause_reason,
        last_error=candidate.last_error,
    )
    decision = decide_legacy_run(
        facts,
        LegacyRunAction.PAUSE,
        LegacyRunContext(
            now=now,
            reason=reason,
            error_detail=error,
            physical_stop_complete=True,
        ),
    )
    if not decision.accepted:
        raise ValueError(decision.reason or "legacy pause rejected")
    if decision.no_op:
        return
    if emitter is not None:
        emitter.emit(legacy_run_event_from_decision(candidate.id, facts, decision, now))
    candidate.status = decision.new_status or candidate.status
    candidate.pause_reason = decision.pause_reason
    candidate.last_error = decision.last_error


def _apply_configured_transition(
    candidate: Run,
    candidate_step: StepState,
    step_config: StepConfig,
    *,
    clock: Clock | None,
    emitter: EventEmitter | None,
    worktree_path: Path | None,
    include_on_complete: bool = True,
    artifact_conditions: dict[str, bool] | None = None,
) -> bool:
    target_step_id, message = evaluate_transition_conditions(
        step_config,
        candidate_step,
        _step_checklist(candidate_step),
        candidate,
        worktree_path,
        include_on_complete=include_on_complete,
        artifact_conditions=artifact_conditions,
    )
    if target_step_id is None:
        return False

    target_index = _find_step_index(candidate, target_step_id)
    if target_index is None:
        _pause_for_transition_error(
            candidate,
            reason="transition_target_missing",
            message=f"Transition target step '{target_step_id}' was not found",
            clock=clock,
            emitter=emitter,
        )
        return True

    current_index = candidate.current_step_index
    if target_index == current_index + 1:
        return False
    if target_index > current_index:
        candidate.current_step_index = target_index
        return True

    for index in range(target_index, current_index + 1):
        _reset_step_for_loop(candidate.steps[index])
    candidate.current_step_index = target_index
    if clock is not None and emitter is not None:
        emitter.emit(
            RunStepBackward(
                timestamp=clock.now(),
                run_id=candidate.id,
                event_type="run_step_backward",
                from_step_index=current_index,
                to_step_index=target_index,
                reason=message or f"Transition condition returned to {target_step_id}",
                transition_tracker_delta={f"{step_config.id}->{target_step_id}": 1},
            )
        )
    return True


def _progress_step_copy(
    candidate: Run,
    routine_config: RoutineConfig | None = None,
    clock: Clock | None = None,
    emitter: EventEmitter | None = None,
    worktree_path: Path | None = None,
    run_config: dict[str, Any] | None = None,
    identity_factory: Callable[[], str] = generate_id,
    artifact_conditions: dict[str, bool] | None = None,
) -> bool:
    """Check and advance step progression after a task status change.

    Marks the current step as completed if all its tasks are terminal,
    then advances ``current_step_index`` past any already-completed steps.
    Stops advancing if the completed step contains a failed task (fail-fast).

    If routine_config is provided, evaluates step conditions and skips steps
    when their conditions are False. Pauses the run if a manual gate (when: "manual")
    is encountered or if condition evaluation raises an error.

    Handles consecutive false-condition steps by evaluating and skipping them
    in sequence until a true-condition step or end of steps is reached.

    Args:
        run: The run state to progress.
        routine_config: The routine config to look up step conditions (optional).
        clock: Clock for generating event timestamps (optional).
        emitter: Event emitter for emitting events (optional).
        worktree_path: Path to worktree for artifact evaluation (optional).
        run_config: Run configuration variables for condition evaluation (optional).

    Returns True if any step was newly marked completed.
    """
    downstream_emitter = emitter
    buffered_emitter = _CollectingEmitter() if emitter is not None else None
    emitter = buffered_emitter
    changed = False
    while candidate.current_step_index < len(candidate.steps):
        candidate_step = candidate.steps[candidate.current_step_index]

        # Before working on this step, check if repeat_for needs expansion
        # (applies to all steps including the first one)
        if (
            not candidate_step.completed
            and not candidate_step.skipped
            and routine_config is not None
        ):
            step_config = _find_step_config(routine_config, candidate_step.config_id)
            if (
                step_config is not None
                and step_config.condition is not None
                and step_config.condition.repeat_for is not None
            ):
                # Check if this step has already been expanded (has injected_vars)
                has_injected_vars = (
                    candidate_step.condition is not None
                    and "injected_vars" in candidate_step.condition
                )

                if not has_injected_vars:
                    # First time seeing this repeat_for - expand it
                    try:
                        repeat_for_expr = step_config.condition.repeat_for
                        var_name, var_path = _parse_repeat_for_expression(repeat_for_expr)
                        items = _get_variable_value_for_repeat(
                            var_path, run_config or {}, candidate
                        )

                        # Validate that items is a list
                        if not isinstance(items, list):
                            _pause_for_progression(
                                candidate,
                                "repeat_for_invalid_type",
                                f"repeat_for variable '{var_path}' resolved to {type(items).__name__}, expected list",
                                clock,
                                emitter,
                            )
                            break

                        # Create N step copies
                        items_list: list[Any] = cast(list[Any], items)
                        if items_list:  # Only expand if list is non-empty
                            copies = _create_repeat_step_copies(
                                candidate_step,
                                items_list,
                                var_name,
                                identity_factory=identity_factory,
                            )

                            # Replace original step with copies in run.steps
                            candidate.steps[
                                candidate.current_step_index : candidate.current_step_index + 1
                            ] = copies

                            # Persist expanded steps to DB immediately via the caller's update
                            changed = True

                            # Continue to next iteration to process the first copy
                            continue
                        else:
                            # Empty list: mark step as skipped with reason "empty list"
                            candidate_step.skipped = True
                            candidate_step.skip_reason = "empty list"
                            candidate_step.completed = True
                            changed = True
                            if clock is not None and emitter is not None:
                                emitter.emit(
                                    StepSkipped(
                                        timestamp=clock.now(),
                                        run_id=candidate.id,
                                        step_index=candidate.current_step_index,
                                        step_id=candidate_step.id,
                                        condition=f"repeat_for '{repeat_for_expr}'",
                                        skip_reason="empty list",
                                    )
                                )
                            # Move to next step
                            if candidate.current_step_index < len(candidate.steps) - 1:
                                candidate.current_step_index += 1
                            else:
                                # At last step, advance past it
                                candidate.current_step_index += 1
                            continue

                    except ValueError as e:
                        _pause_for_progression(
                            candidate,
                            "repeat_for_resolution_error",
                            f"repeat_for resolution error: {str(e)}",
                            clock,
                            emitter,
                        )
                        break

        # Before working on this step, check if its condition should skip it
        # (applies to all steps including the first one)
        # Skip condition evaluation if any task has already started (gate already passed)
        any_task_started = any(t.status != TaskStatus.PENDING for t in candidate_step.tasks)
        if (
            not candidate_step.completed
            and not candidate_step.skipped
            and not any_task_started
            and routine_config is not None
        ):
            step_config = _find_step_config(routine_config, candidate_step.config_id)
            if step_config is not None and step_config.condition is not None:
                condition = step_config.condition
                if condition.when is not None:
                    # Special case: manual gate
                    if condition.when == "manual":
                        _pause_for_progression(candidate, "manual_gate", None, clock, emitter)
                        break

                    # Evaluate the condition for the current step
                    try:
                        evaluator = ConditionEvaluator()
                        variables: dict[str, Any] = dict(run_config) if run_config else {}

                        # If step has injected_vars (from repeat_for expansion), merge them into variables
                        if (
                            candidate_step.condition is not None
                            and "injected_vars" in candidate_step.condition
                        ):
                            injected = candidate_step.condition.get("injected_vars", {})
                            if isinstance(injected, dict):
                                variables.update(cast(dict[str, Any], injected))

                        step_outcomes = _build_step_outcomes(candidate)
                        result = evaluator.evaluate(condition.when, variables, step_outcomes)

                        if result is False:
                            # Skip this step - mark as skipped and completed without doing work
                            candidate_step.skipped = True
                            candidate_step.skip_reason = (
                                f"Condition '{condition.when}' evaluated to false"
                            )
                            candidate_step.completed = True
                            changed = True
                            if clock is not None and emitter is not None:
                                emitter.emit(
                                    StepSkipped(
                                        timestamp=clock.now(),
                                        run_id=candidate.id,
                                        step_index=candidate.current_step_index,
                                        step_id=candidate_step.id,
                                        condition=condition.when,
                                        skip_reason=candidate_step.skip_reason,
                                    )
                                )
                            # Move to next step
                            if candidate.current_step_index < len(candidate.steps) - 1:
                                candidate.current_step_index += 1
                            else:
                                # At last step, advance past it
                                candidate.current_step_index += 1
                            continue
                        elif result is None:
                            # Manual gate from evaluator
                            _pause_for_progression(candidate, "manual_gate", None, clock, emitter)
                            break
                        # result is True - proceed normally
                    except ConditionEvalError as e:
                        _pause_for_progression(
                            candidate,
                            "condition_eval_error",
                            f"Condition evaluation error: {e.message}",
                            clock,
                            emitter,
                        )
                        break

        if not candidate_step.completed and is_step_complete(candidate_step):
            candidate_step.completed = True
            changed = True
            if clock is not None and emitter is not None:
                emitter.emit(
                    StepCompleted(
                        timestamp=clock.now(),
                        run_id=candidate.id,
                        event_type="step_completed",
                        step_index=candidate.current_step_index,
                        step_id=candidate_step.id,
                    )
                )
        if not candidate_step.completed:
            # Step not complete, can't advance
            break

        # Step is complete. Explicit conditional transitions can intentionally
        # route failed steps, but ordinary failures still fail-fast.
        if step_has_failure(candidate_step):
            if routine_config is not None:
                step_config = _find_step_config(routine_config, candidate_step.config_id)
                if step_config is not None and step_config.transitions is not None:
                    if _apply_configured_transition(
                        candidate,
                        candidate_step,
                        step_config,
                        clock=clock,
                        emitter=emitter,
                        worktree_path=worktree_path,
                        include_on_complete=False,
                        artifact_conditions=artifact_conditions,
                    ):
                        changed = True
                        if candidate.status == RunStatus.PAUSED:
                            break
                        continue
            break

        if routine_config is not None:
            step_config = _find_step_config(routine_config, candidate_step.config_id)
            if step_config is not None and step_config.transitions is not None:
                if _apply_configured_transition(
                    candidate,
                    candidate_step,
                    step_config,
                    clock=clock,
                    emitter=emitter,
                    worktree_path=worktree_path,
                    artifact_conditions=artifact_conditions,
                ):
                    changed = True
                    if candidate.status == RunStatus.PAUSED:
                        break
                    continue

        # Try to advance to next step
        if candidate.current_step_index >= len(candidate.steps) - 1:
            # We're on the last step - evaluate its condition if present and not yet evaluated
            if not candidate_step.skipped and routine_config is not None:
                step_config = _find_step_config(routine_config, candidate_step.config_id)
                if step_config is not None and step_config.condition is not None:
                    condition = step_config.condition
                    if condition.when is not None:
                        # Special case: manual gate
                        if condition.when == "manual":
                            _pause_for_progression(candidate, "manual_gate", None, clock, emitter)
                            break

                        # Evaluate the condition for the last step
                        try:
                            evaluator = ConditionEvaluator()
                            variables = run_config or {}
                            step_outcomes = _build_step_outcomes(candidate)
                            result = evaluator.evaluate(condition.when, variables, step_outcomes)

                            if result is False:
                                # Skip the last step
                                candidate_step.skipped = True
                                candidate_step.skip_reason = (
                                    f"Condition '{condition.when}' evaluated to false"
                                )
                                changed = True
                                if clock is not None and emitter is not None:
                                    emitter.emit(
                                        StepSkipped(
                                            timestamp=clock.now(),
                                            run_id=candidate.id,
                                            step_index=candidate.current_step_index,
                                            step_id=candidate_step.id,
                                            condition=condition.when,
                                            skip_reason=candidate_step.skip_reason,
                                        )
                                    )
                                # Advance past the last step so the while loop exits
                                candidate.current_step_index += 1
                                continue
                            elif result is None:
                                # Manual gate from evaluator
                                _pause_for_progression(
                                    candidate, "manual_gate", None, clock, emitter
                                )
                                break
                            # result is True - proceed normally
                        except ConditionEvalError as e:
                            _pause_for_progression(
                                candidate,
                                "condition_eval_error",
                                f"Condition evaluation error: {e.message}",
                                clock,
                                emitter,
                            )
                            break
            # All steps done (no more steps to advance to)
            break
        else:
            # Not the last step - advance to the next step
            candidate.current_step_index += 1
            candidate_next_step = candidate.steps[candidate.current_step_index]

            # Evaluate the next step's condition if we have routine config
            if routine_config is not None:
                step_config = _find_step_config(routine_config, candidate_next_step.config_id)

                if step_config is not None and step_config.condition is not None:
                    condition = step_config.condition

                    # Evaluate condition.when if present
                    if condition.when is not None:
                        # Special case: manual gate
                        if condition.when == "manual":
                            # Pause the run for manual gate
                            _pause_for_progression(candidate, "manual_gate", None, clock, emitter)
                            break

                        # Evaluate the condition expression
                        try:
                            evaluator = ConditionEvaluator()
                            variables = run_config or {}
                            step_outcomes = _build_step_outcomes(candidate)
                            result = evaluator.evaluate(condition.when, variables, step_outcomes)

                            if result is False:
                                # Skip this step and continue to next
                                candidate_next_step.skipped = True
                                candidate_next_step.skip_reason = (
                                    f"Condition '{condition.when}' evaluated to false"
                                )
                                # Mark as completed so the while loop can continue advancing
                                candidate_next_step.completed = True
                                changed = True
                                if clock is not None and emitter is not None:
                                    emitter.emit(
                                        StepSkipped(
                                            timestamp=clock.now(),
                                            run_id=candidate.id,
                                            step_index=candidate.current_step_index,
                                            step_id=candidate_next_step.id,
                                            condition=condition.when,
                                            skip_reason=candidate_next_step.skip_reason,
                                        )
                                    )
                                # Continue to evaluate next step in the while loop
                                continue
                            elif result is None:
                                # Manual gate (None from evaluator)
                                _pause_for_progression(
                                    candidate, "manual_gate", None, clock, emitter
                                )
                                break
                            # If result is True, proceed normally (don't skip)
                        except ConditionEvalError as e:
                            # Pause the run with error detail
                            _pause_for_progression(
                                candidate,
                                "condition_eval_error",
                                f"Condition evaluation error: {e.message}",
                                clock,
                                emitter,
                            )
                            break
    if downstream_emitter is not None and buffered_emitter is not None:
        completed_step_ids = {step.id for step in candidate.steps if step.completed}
        for event in buffered_emitter.events:
            if isinstance(event, StepCompleted) and event.step_id not in completed_step_ids:
                continue
            downstream_emitter.emit(event)
    return changed


def check_step_progression(
    run: Run,
    routine_config: RoutineConfig | None = None,
    clock: Clock | None = None,
    emitter: EventEmitter | None = None,
    worktree_path: Path | None = None,
    run_config: dict[str, Any] | None = None,
) -> bool:
    """Compatibility adapter for in-memory callers; product paths use the decision."""
    artifact_conditions: dict[str, bool] = {}
    if worktree_path is not None:
        for condition, filename in (
            ("has_unresolved_conflicts", "CONFLICTS.md"),
            ("has_open_questions", "design-questions.md"),
        ):
            path = worktree_path / filename
            artifact_conditions[condition] = path.exists() and "[ ]" in path.read_text()
    now = clock.now() if clock is not None else datetime.min
    decision = decide_step_progression(
        run,
        routine_config,
        StepDecisionContext(
            now=now,
            identity_seed=generate_id(),
            run_config=run_config,
            artifact_conditions=artifact_conditions,
        ),
    )
    run.steps = decision.run.steps
    run.current_step_index = decision.run.current_step_index
    run.transition_tracker = decision.run.transition_tracker
    if emitter is not None:
        for event in decision.events:
            emitter.emit(event)
    if decision.run_action is not None:
        facts = LegacyRunFacts(
            status=run.status,
            pause_reason=run.pause_reason,
            last_error=run.last_error,
        )
        run_decision = decide_legacy_run(
            facts,
            decision.run_action,
            LegacyRunContext(
                now=now,
                reason=decision.run_reason,
                error_detail=decision.run_error,
                physical_stop_complete=True,
            ),
        )
        if not run_decision.accepted:
            raise ValueError(run_decision.reason or "legacy pause rejected")
        if not run_decision.no_op:
            if emitter is not None:
                emitter.emit(legacy_run_event_from_decision(run.id, facts, run_decision, now))
            run.status = run_decision.new_status or run.status
            run.pause_reason = run_decision.pause_reason
            run.last_error = run_decision.last_error
    return decision.changed


def _find_step_config(routine_config: RoutineConfig, step_config_id: str) -> StepConfig | None:
    """Find a step config by its config_id in the routine."""
    for step in routine_config.steps:
        if step.id == step_config_id:
            return step
    return None


def _build_step_outcomes(run: Run) -> dict[str, StepOutcome]:
    """Build StepOutcome objects for all completed/skipped steps in the run.

    This provides context for condition evaluation about previous steps.
    """
    outcomes: dict[str, StepOutcome] = {}
    for step in run.steps:
        if step.completed or step.skipped:
            has_failures = step_has_failure(step) if step.completed else False
            all_passed = (
                not has_failures
                and all(
                    t.status == TaskStatus.COMPLETED for t in step.tasks if t.parent_task_id is None
                )
                if step.completed
                else False
            )
            any_completed = any(
                t.status == TaskStatus.COMPLETED for t in step.tasks if t.parent_task_id is None
            )
            outcomes[step.config_id] = StepOutcome(
                has_failures=has_failures,
                all_passed=all_passed,
                any_completed=any_completed,
                completed=step.completed,
                skipped=step.skipped,
            )
    return outcomes


def _parse_repeat_for_expression(repeat_for: str) -> tuple[str, str]:
    """Parse a repeat_for expression to extract variable name and path.

    Args:
        repeat_for: Expression like "item in context.items" or "env in config.environments"

    Returns:
        Tuple of (variable_name, variable_path)

    Raises:
        ValueError: If expression is malformed
    """
    parts = repeat_for.strip().split()
    if len(parts) < 3 or parts[1].lower() != "in":
        raise ValueError(
            f"Invalid repeat_for expression: '{repeat_for}'. "
            f"Expected format: 'var_name in context.path' or 'var_name in config.path'"
        )
    var_name = parts[0]
    var_path = " ".join(parts[2:])  # Handle paths with spaces (unlikely but safe)
    return var_name, var_path


def _get_variable_value_for_repeat(var_path: str, run_config: dict[str, Any], run: Run) -> Any:
    """Resolve a variable value for repeat_for expansion.

    Supports resolving from:
    1. Run configuration using "context.*" paths
    2. Prior step outputs using "steps.STEP_ID.*" paths

    The variable is accessed from the run_config dictionary first, then from prior
    step outputs if not found in run_config.

    Args:
        var_path: Variable path like "context.items" (resolves from run_config) or
                  "steps.S1.output" (resolves from step outputs)
        run_config: Run configuration dict
        run: The run state with steps and their outputs

    Returns:
        The resolved variable value

    Raises:
        ValueError: If variable cannot be resolved or is not a valid path
    """
    # Handle direct config references
    parts = var_path.strip().split(".")
    if not parts:
        raise ValueError(f"Invalid variable path: {var_path}")

    # Try to resolve from run_config first (context.*)
    if parts[0] == "context":
        # "context.x" resolves from run_config
        value: Any = run_config
        for part in parts[1:]:
            if not isinstance(value, dict):
                raise ValueError(
                    f"Cannot access {part} on {type(value).__name__} (resolving '{var_path}')"
                )
            value_dict: dict[str, Any] = cast(dict[str, Any], value)
            value = value_dict.get(part)
        if value is None:
            raise ValueError(f"Variable not found in context: {var_path}")
        return value

    # Try to resolve from prior step outputs (steps.STEP_ID.output)
    if parts[0] == "steps":
        if len(parts) < 3:
            raise ValueError(
                f"Invalid steps path: '{var_path}'. "
                f"Expected format: 'steps.STEP_ID.output' or 'steps.STEP_ID.task_outputs'"
            )

        step_config_id = parts[1]
        property_name = parts[2]

        # Find the completed step with this config_id
        matching_step = None
        for step in run.steps:
            if step.config_id == step_config_id:
                matching_step = step
                break

        if matching_step is None:
            raise ValueError(f"Step with config_id '{step_config_id}' not found in run")

        if not matching_step.completed:
            raise ValueError(
                f"Step '{step_config_id}' is not yet completed, cannot access its outputs"
            )

        # Extract the outputs based on the property name
        if property_name == "output":
            # Return list of all agent outputs from completed tasks in the step
            outputs: list[str] = []
            for task in matching_step.tasks:
                # Skip child tasks (from fan-out)
                if task.parent_task_id is not None:
                    continue
                # Get the most recent completed attempt's output
                if task.status == TaskStatus.COMPLETED and task.attempts:
                    for attempt in reversed(task.attempts):
                        if attempt.agent_output:
                            outputs.append(attempt.agent_output)
                            break
            return outputs

        elif property_name == "task_outputs":
            # Return dict of {task_id: output} for all tasks in the step
            task_outputs: dict[str, str] = {}
            for task in matching_step.tasks:
                if task.parent_task_id is not None:
                    continue
                if task.status == TaskStatus.COMPLETED and task.attempts:
                    for attempt in reversed(task.attempts):
                        if attempt.agent_output:
                            task_outputs[task.config_id] = attempt.agent_output
                            break
            return task_outputs

        else:
            raise ValueError(
                f"Unsupported property on step output: '{property_name}'. "
                f"Expected 'output' or 'task_outputs'"
            )

    raise ValueError(
        f"Unsupported variable path: '{var_path}'. "
        f"Expected 'context.*' for run config or 'steps.*' for prior step outputs."
    )


def _create_repeat_step_copies(
    original_step: StepState,
    items: list[Any],
    var_name: str,
    identity_factory: Callable[[], str] = generate_id,
) -> list[StepState]:
    """Create N copies of a step for each item in a list.

    Args:
        original_step: The original StepState to copy
        items: List of items to iterate over
        var_name: Name of the variable to inject (e.g., "item")

    Returns:
        List of N new StepState objects with injected item and item_index
    """
    import copy

    copies: list[StepState] = []
    count = len(items)

    for index, item in enumerate(items):
        # Create a deep copy of the original step
        step_copy = copy.deepcopy(original_step)

        # Generate new ID: {original_id}-{index}
        step_copy.id = f"{original_step.id}-{index}"

        # Update title: {original_title} [{index + 1}/{count}]
        step_copy.title = f"{original_step.title} [{index + 1}/{count}]"

        # Generate unique IDs for each task copy to avoid PK collisions
        # when multiple copies are persisted to the DB.
        for task in step_copy.tasks:
            task.id = identity_factory()
            # Also regenerate attempt IDs to avoid collisions
            for attempt in task.attempts:
                attempt.id = identity_factory()

        # Create injected variables dict in step condition if not present
        if step_copy.condition is None:
            step_copy.condition = {}

        # Store injected variables for template substitution
        # These will be available during prompt building
        if "injected_vars" not in step_copy.condition:
            step_copy.condition["injected_vars"] = {}

        step_copy.condition["injected_vars"][var_name] = item
        step_copy.condition["injected_vars"]["item_index"] = index

        copies.append(step_copy)

    return copies


def check_run_completion(run: Run, now: datetime) -> RunStatus | None:
    """Check if a run should auto-transition to COMPLETED or FAILED.

    Returns the new RunStatus if a transition should occur, or None if
    the run should remain in its current status.

    Triggers on ACTIVE runs when either:
    - All steps are completed (normal completion)
    - A completed step contains a failed task (fail-fast)
    """
    decision = decide_run_completion(run)
    if decision.action is None:
        return None
    new_status = (
        RunStatus.FAILED if decision.action == LegacyRunAction.FAIL else RunStatus.COMPLETED
    )
    run.status = new_status
    run.completed_at = now
    return new_status


# --- Backward Transitions ---


def evaluate_condition(
    condition: str,
    checklist: list[ChecklistItem],
    run: Run,
    worktree_path: Path | None = None,
    artifact_conditions: dict[str, bool] | None = None,
) -> bool:
    """Evaluate a named condition.

    Args:
        condition: The condition identifier to evaluate
        checklist: The checklist items for the current task
        run: The run state (for artifact checking)
        worktree_path: Optional path to the worktree for artifact checks

    Returns:
        True if the condition is met, False otherwise
    """
    # Built-in conditions
    if condition == "has_unresolved_conflicts":
        if artifact_conditions is not None:
            return artifact_conditions.get(condition, False)
        # Check if CONFLICTS.md exists and has unresolved items
        if worktree_path is None:
            return False
        conflicts_path = worktree_path / "CONFLICTS.md"
        if not conflicts_path.exists():
            return False
        # Simple heuristic: file exists and contains "[ ]" (unresolved items)
        content = conflicts_path.read_text()
        return "[ ]" in content

    if condition == "has_open_questions":
        if artifact_conditions is not None:
            return artifact_conditions.get(condition, False)
        # Check if design-questions.md exists and has unanswered questions
        if worktree_path is None:
            return False
        questions_path = worktree_path / "design-questions.md"
        if not questions_path.exists():
            return False
        # Simple heuristic: file exists and contains "[ ]" (open questions)
        content = questions_path.read_text()
        return "[ ]" in content

    if condition == "checklist_incomplete":
        # Any CRITICAL items not done
        return any(
            item.priority == Priority.CRITICAL and item.status != ChecklistStatus.DONE
            for item in checklist
        )

    if condition == "super_parent_has_unresolved_inventory":
        inventory = run.oversight_state.get("target_inventory")
        if not isinstance(inventory, list):
            return True
        for item in cast(list[object], inventory):
            if not isinstance(item, dict):
                return True
            item_dict = cast(dict[str, Any], item)
            if (
                item_dict.get("in_scope", True) is not False
                and item_dict.get("resolved") is not True
            ):
                return True
        return False

    # Custom conditions via checklist items with special IDs
    if condition.startswith("checklist:"):
        item_id = condition.split(":", 1)[1]
        item = next((i for i in checklist if i.req_id == item_id), None)
        return item is not None and item.status != ChecklistStatus.DONE

    return False


def evaluate_transition_conditions(
    step_config: StepConfig,
    current_step: StepState,
    checklist: list[ChecklistItem],
    run: Run,
    worktree_path: Path | None = None,
    *,
    include_on_complete: bool = True,
    artifact_conditions: dict[str, bool] | None = None,
) -> tuple[str | None, str | None]:
    """Evaluate transition conditions and return target step ID.

    Args:
        step_config: The step configuration with transition rules
        current_step: The current step state
        checklist: The checklist items for evaluation
        run: The run state
        worktree_path: Optional path to the worktree

    Returns:
        A tuple of (target_step_id, message). Returns (None, None) if should proceed normally.
    """
    if step_config.transitions is None:
        return None, None

    # Initialize transition tracker if not present
    if run.transition_tracker is None:
        run.transition_tracker = TransitionTracker()

    # Evaluate conditions in order
    for cond in step_config.transitions.on_condition:
        # Check max iterations
        if not run.transition_tracker.can_transition(
            step_config.id, cond.target, cond.max_iterations
        ):
            continue  # Max iterations reached, skip this condition

        # Evaluate the condition
        if evaluate_condition(cond.condition, checklist, run, worktree_path, artifact_conditions):
            # Record the transition
            run.transition_tracker.record_transition(step_config.id, cond.target)
            return cond.target, cond.message

    # No conditions met, use on_complete if specified and allowed.
    if include_on_complete:
        return step_config.transitions.on_complete, None
    return None, None
