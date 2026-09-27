"""Test fixture adapters for pure decisions, with no production compatibility API.

Existing scenario assertions consume mutable fixture objects. These adapters
apply copies returned by the public decision owners to those test fixtures only.
"""

from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from orchestrator.config import RoutineConfig, RunStatus
from orchestrator.state import Run, TaskState
from orchestrator.workflow import (
    Clock,
    EventEmitter,
    GateBlockedError,
    TaskAction,
    TaskDecisionContext,
    StepDecisionContext,
    TransitionResult,
    decide_task_transition,
    decide_step_progression,
    decide_run_completion,
)
from orchestrator.workflow.legacy_policy import (
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    decide_legacy_run,
    legacy_run_event_from_decision,
)


def generate_id() -> str:
    return uuid4().hex


def _apply_task_decision_to_legacy_object(
    task: TaskState, action: TaskAction, context: TaskDecisionContext
) -> TransitionResult:
    """Apply a pure decision to a mutable test fixture."""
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


def apply_to_building_decision(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.START_BUILDING,
        TaskDecisionContext(now=now, new_attempt_id=generate_id()),
    )


def apply_to_verifying_decision(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.SUBMIT_FOR_VERIFICATION, TaskDecisionContext(now=datetime.min)
    )


def apply_to_recovering_decision(task: TaskState, failure_reason: str) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.RECOVER,
        TaskDecisionContext(now=datetime.min, failure_reason=failure_reason),
    )


def apply_to_pending_clarification_decision(task: TaskState, request_id: str) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.REQUEST_CLARIFICATION,
        TaskDecisionContext(now=datetime.min, request_id=request_id),
    )


def apply_from_clarification_decision(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.RESUME_CLARIFICATION, TaskDecisionContext(now=datetime.min)
    )


def apply_to_pending_approval_decision(task: TaskState) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.REQUEST_APPROVAL, TaskDecisionContext(now=datetime.min)
    )


def apply_from_approval_decision(
    task: TaskState, approved: bool, now: datetime
) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.APPROVE if approved else TaskAction.REJECT,
        TaskDecisionContext(now=now, new_attempt_id=generate_id() if not approved else None),
    )


def apply_after_verification_decision(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=now, new_attempt_id=generate_id()),
    )


def apply_force_accept_decision(task: TaskState, now: datetime) -> TransitionResult:
    return _apply_task_decision_to_legacy_object(
        task, TaskAction.FORCE_ACCEPT, TaskDecisionContext(now=now)
    )


def apply_step_progression_decision(
    run: Run,
    routine_config: RoutineConfig | None = None,
    clock: Clock | None = None,
    emitter: EventEmitter | None = None,
    worktree_path: Path | None = None,
    run_config: dict[str, Any] | None = None,
) -> bool:
    """Apply the pure step decision and its run intent to a test fixture."""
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


def apply_run_completion_decision(run: Run, now: datetime) -> RunStatus | None:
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


def artifact_facts(worktree_path: Path | None) -> dict[str, bool]:
    if worktree_path is None:
        return {}
    return {
        name: (worktree_path / filename).exists()
        and "[ ]" in (worktree_path / filename).read_text()
        for name, filename in (
            ("has_unresolved_conflicts", "CONFLICTS.md"),
            ("has_open_questions", "design-questions.md"),
        )
    }


def evaluate_condition_fixture(condition, checklist, run, worktree_path=None):
    from orchestrator.workflow import evaluate_condition

    return evaluate_condition(condition, checklist, run, artifact_facts(worktree_path))


def apply_transition_conditions_decision(
    step_config, current_step, checklist, run, worktree_path=None
):
    from orchestrator.workflow import decide_transition_conditions

    decision = decide_transition_conditions(
        step_config, current_step, checklist, run, artifact_conditions=artifact_facts(worktree_path)
    )
    run.transition_tracker = decision.transition_tracker
    return decision.target_step_id, decision.message
