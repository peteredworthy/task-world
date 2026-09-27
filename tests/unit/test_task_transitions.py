"""Tests for task state machine transitions."""

from datetime import datetime, timezone

import pytest

from orchestrator.config import ChecklistStatus, Priority, RunStatus, TaskStatus
from orchestrator.state.models import Attempt, ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow import (
    GateBlockedError,
    StepDecisionContext,
    TaskAction,
    TaskDecisionContext,
    decide_run_completion,
    decide_step_progression,
    decide_task_transition,
    is_step_complete,
)
from tests.legacy_decision_helpers import (
    apply_after_verification_decision,
    apply_run_completion_decision,
    apply_step_progression_decision,
    apply_to_building_decision,
    apply_to_verifying_decision,
)

NOW = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
LATER = datetime(2025, 1, 15, 11, 0, 0, tzinfo=timezone.utc)


def _task(
    status: TaskStatus = TaskStatus.PENDING,
    max_attempts: int = 3,
    checklist: list[ChecklistItem] | None = None,
) -> TaskState:
    return TaskState(
        id="task-1",
        config_id="T-01",
        status=status,
        max_attempts=max_attempts,
        checklist=checklist or [],
    )


def _done_checklist() -> list[ChecklistItem]:
    return [
        ChecklistItem(
            req_id="R1",
            desc="Req 1",
            priority=Priority.CRITICAL,
            status=ChecklistStatus.DONE,
            grade="A",
        ),
    ]


def _failing_checklist() -> list[ChecklistItem]:
    return [
        ChecklistItem(
            req_id="R1",
            desc="Req 1",
            priority=Priority.CRITICAL,
            status=ChecklistStatus.DONE,
            grade="D",
            grade_reason="Needs improvement",
        ),
    ]


# --- apply_to_building_decision ---


def test_pending_to_building() -> None:
    task = _task(status=TaskStatus.PENDING)
    result = apply_to_building_decision(task, NOW)
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING
    assert task.status == TaskStatus.BUILDING
    assert len(task.attempts) == 1
    assert task.attempts[0].attempt_num == 1
    assert task.attempts[0].started_at == NOW
    assert task.current_attempt == 1


def test_building_from_invalid_state() -> None:
    task = _task(status=TaskStatus.COMPLETED)
    result = apply_to_building_decision(task, NOW)
    assert result.success is False
    assert result.error is not None


def test_building_from_verifying_for_revision() -> None:
    task = _task(status=TaskStatus.VERIFYING)
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1
    result = apply_to_building_decision(task, LATER)
    assert result.success is True
    assert task.current_attempt == 2
    assert len(task.attempts) == 2


@pytest.mark.parametrize(
    "action",
    [TaskAction.RECOVERY_RETRY, TaskAction.RECOVERY_SKIP, TaskAction.RECOVERY_ABANDON],
)
def test_recovery_completion_actions_reject_non_recovering_task(action: TaskAction) -> None:
    task = _task(status=TaskStatus.BUILDING)
    decision = decide_task_transition(
        task,
        action,
        TaskDecisionContext(now=NOW, new_attempt_id="retry-attempt", notes="notes"),
    )
    assert not decision.accepted
    assert "recovery" in (decision.reason or "")
    assert decision.task == task


# --- apply_to_verifying_decision ---


def test_building_to_verifying_gate_passes() -> None:
    task = _task(
        status=TaskStatus.BUILDING,
        checklist=_done_checklist(),
    )
    task.current_attempt = 1
    task.attempts = [Attempt(attempt_num=1, started_at=NOW)]
    result = apply_to_verifying_decision(task)
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING
    assert result.gate_result is not None
    assert result.gate_result.passed is True


def test_building_to_verifying_gate_blocks() -> None:
    task = _task(
        status=TaskStatus.BUILDING,
        checklist=[
            ChecklistItem(
                req_id="R1",
                desc="Req 1",
                priority=Priority.CRITICAL,
                status=ChecklistStatus.OPEN,
            ),
        ],
    )
    task.current_attempt = 1
    task.attempts = [Attempt(attempt_num=1, started_at=NOW)]
    # Should raise GateBlockedError when checklist gate fails
    with pytest.raises(GateBlockedError) as exc_info:
        apply_to_verifying_decision(task)
    assert exc_info.value.gate_name == "checklist"
    assert len(exc_info.value.blocking_items) > 0
    # Task status should remain BUILDING
    assert task.status == TaskStatus.BUILDING


def test_verifying_from_invalid_state() -> None:
    task = _task(status=TaskStatus.PENDING)
    result = apply_to_verifying_decision(task)
    assert result.success is False
    assert result.error is not None


def test_pending_clarification_cannot_submit_for_verification() -> None:
    task = _task(
        status=TaskStatus.PENDING_USER_ACTION,
        checklist=_done_checklist(),
    )
    task.pending_action_type = "clarification"
    task.pending_clarification_id = "clarification-123"

    result = apply_to_verifying_decision(task)

    assert result.success is False
    assert result.error == "Cannot verify from pending_user_action"
    assert task.status == TaskStatus.PENDING_USER_ACTION
    assert task.pending_action_type == "clarification"
    assert task.pending_clarification_id == "clarification-123"


# --- apply_after_verification_decision ---


def test_verification_passes() -> None:
    task = _task(status=TaskStatus.VERIFYING, checklist=_done_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    result = apply_after_verification_decision(task, LATER)
    assert result.success is True
    assert result.new_status == TaskStatus.COMPLETED
    assert task.status == TaskStatus.COMPLETED
    assert task.attempts[-1].completed_at == LATER
    assert task.attempts[-1].outcome == "passed"


def test_verification_fails_with_retries() -> None:
    task = _task(status=TaskStatus.VERIFYING, max_attempts=3, checklist=_failing_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    result = apply_after_verification_decision(task, LATER)
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING  # Revision
    assert task.current_attempt == 2
    assert len(task.attempts) == 2  # Original + revision
    assert task.attempts[0].outcome == "revision_needed"


def test_verification_fails_max_attempts() -> None:
    task = _task(status=TaskStatus.VERIFYING, max_attempts=1, checklist=_failing_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    result = apply_after_verification_decision(task, LATER)
    assert result.success is True
    assert result.new_status == TaskStatus.FAILED
    assert task.status == TaskStatus.FAILED
    assert task.attempts[-1].outcome == "failed"
    assert result.error is not None
    assert "Max attempts" in result.error


def test_verification_from_invalid_state() -> None:
    task = _task(status=TaskStatus.BUILDING)
    result = apply_after_verification_decision(task, NOW)
    assert result.success is False
    assert result.error is not None


def test_attempt_numbering_through_lifecycle() -> None:
    """Full lifecycle: build -> verify(fail) -> rebuild -> verify(pass)."""
    task = _task(
        status=TaskStatus.PENDING,
        max_attempts=3,
        checklist=_failing_checklist(),
    )

    # Start building (attempt 1)
    apply_to_building_decision(task, NOW)
    assert task.current_attempt == 1

    # Mark checklist done for gate
    for item in task.checklist:
        item.status = ChecklistStatus.DONE

    # Submit for verification
    apply_to_verifying_decision(task)
    assert task.status == TaskStatus.VERIFYING

    # Verification fails -> revision (attempt 2)
    apply_after_verification_decision(task, LATER)
    assert task.status == TaskStatus.BUILDING
    assert task.current_attempt == 2

    # Fix the grade for pass
    for item in task.checklist:
        item.grade = "A"
        item.grade_reason = None

    # Submit again
    apply_to_verifying_decision(task)

    # Now should pass
    result = apply_after_verification_decision(task, LATER)
    assert result.success is True
    assert result.new_status == TaskStatus.COMPLETED
    assert len(task.attempts) == 2  # attempt 1 (failed) + attempt 2 (passed)


def test_grade_result_returned() -> None:
    task = _task(status=TaskStatus.VERIFYING, checklist=_done_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    result = apply_after_verification_decision(task, LATER)
    assert result.grade_result is not None
    assert result.grade_result.passed is True


# --- grade snapshots ---


def test_grade_snapshot_captured_on_pass() -> None:
    """Passing verification snapshots grades into the attempt."""
    task = _task(status=TaskStatus.VERIFYING, checklist=_done_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    apply_after_verification_decision(task, LATER)
    snapshot = task.attempts[0].grade_snapshot
    assert len(snapshot) == 1
    assert snapshot[0].req_id == "R1"
    assert snapshot[0].grade == "A"
    assert snapshot[0].grade_reason is None


def test_grade_snapshot_captured_on_revision() -> None:
    """Failed verification also snapshots grades before creating revision attempt."""
    task = _task(status=TaskStatus.VERIFYING, max_attempts=3, checklist=_failing_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    apply_after_verification_decision(task, LATER)
    # Attempt 1 (the failed one) should have the snapshot
    snapshot = task.attempts[0].grade_snapshot
    assert len(snapshot) == 1
    assert snapshot[0].req_id == "R1"
    assert snapshot[0].grade == "D"
    assert snapshot[0].grade_reason == "Needs improvement"
    # Attempt 2 (revision) should not yet have a snapshot
    assert task.attempts[1].grade_snapshot == []


def test_grade_snapshot_per_attempt_through_lifecycle() -> None:
    """Each attempt preserves its own independent grade snapshot."""
    task = _task(
        status=TaskStatus.PENDING,
        max_attempts=3,
        checklist=[
            ChecklistItem(
                req_id="R1",
                desc="Req 1",
                priority=Priority.CRITICAL,
                status=ChecklistStatus.DONE,
                grade="D",
                grade_reason="Bad",
            ),
        ],
    )

    # Attempt 1: build -> verify (fail)
    apply_to_building_decision(task, NOW)
    apply_to_verifying_decision(task)
    apply_after_verification_decision(task, LATER)
    assert task.status == TaskStatus.BUILDING  # revision

    # Fix grade for attempt 2
    task.checklist[0].grade = "A"
    task.checklist[0].grade_reason = "Fixed"

    # Attempt 2: verify (pass)
    apply_to_verifying_decision(task)
    apply_after_verification_decision(task, LATER)
    assert task.status == TaskStatus.COMPLETED

    # Verify independent snapshots
    snap1 = task.attempts[0].grade_snapshot
    assert snap1[0].grade == "D"
    assert snap1[0].grade_reason == "Bad"

    snap2 = task.attempts[1].grade_snapshot
    assert snap2[0].grade == "A"
    assert snap2[0].grade_reason == "Fixed"


def test_grade_snapshot_on_max_attempts_failure() -> None:
    """Grade snapshot captured even when task reaches max attempts and fails."""
    task = _task(status=TaskStatus.VERIFYING, max_attempts=1, checklist=_failing_checklist())
    task.attempts.append(Attempt(attempt_num=1, started_at=NOW))
    task.current_attempt = 1

    apply_after_verification_decision(task, LATER)
    assert task.status == TaskStatus.FAILED
    snapshot = task.attempts[0].grade_snapshot
    assert len(snapshot) == 1
    assert snapshot[0].grade == "D"


# --- is_step_complete ---


def test_step_complete_all_tasks_completed() -> None:
    step = StepState(
        id="step-1",
        config_id="S-01",
        tasks=[
            TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
            TaskState(id="t2", config_id="T-02", status=TaskStatus.COMPLETED),
        ],
    )
    assert is_step_complete(step) is True


def test_step_complete_mixed_terminal() -> None:
    step = StepState(
        id="step-1",
        config_id="S-01",
        tasks=[
            TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
            TaskState(id="t2", config_id="T-02", status=TaskStatus.FAILED),
        ],
    )
    assert is_step_complete(step) is True


def test_step_not_complete_task_building() -> None:
    step = StepState(
        id="step-1",
        config_id="S-01",
        tasks=[
            TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
            TaskState(id="t2", config_id="T-02", status=TaskStatus.BUILDING),
        ],
    )
    assert is_step_complete(step) is False


def test_step_not_complete_task_pending() -> None:
    step = StepState(
        id="step-1",
        config_id="S-01",
        tasks=[
            TaskState(id="t1", config_id="T-01", status=TaskStatus.PENDING),
        ],
    )
    assert is_step_complete(step) is False


def test_step_complete_empty_tasks() -> None:
    step = StepState(id="step-1", config_id="S-01", tasks=[])
    assert is_step_complete(step) is True


# --- apply_step_progression_decision ---


def test_step_progression_advances_index() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-2",
                config_id="S-02",
                tasks=[TaskState(id="t2", config_id="T-02", status=TaskStatus.PENDING)],
            ),
        ],
    )
    changed = apply_step_progression_decision(run)
    assert changed is True
    assert run.steps[0].completed is True
    assert run.current_step_index == 1


def test_step_progression_decision_preserves_input() -> None:
    run = Run(
        id="run-pure",
        repo_name="test",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[_task(status=TaskStatus.COMPLETED)],
            ),
            StepState(id="step-2", config_id="S-02", tasks=[_task()]),
        ],
    )
    before = run.model_dump_json()

    context = StepDecisionContext(now=NOW, identity_seed="i")
    first = decide_step_progression(run, None, context)
    second = decide_step_progression(run, None, context)

    assert first == second
    assert first.run.current_step_index == 1
    assert run.model_dump_json() == before


def test_step_progression_no_change_when_not_done() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.BUILDING)],
            ),
        ],
    )
    changed = apply_step_progression_decision(run)
    assert changed is False
    assert run.steps[0].completed is False
    assert run.current_step_index == 0


def test_step_progression_advances_past_multiple_complete() -> None:
    """If steps 0 and 1 are both complete, index should advance to 2."""
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-2",
                config_id="S-02",
                tasks=[TaskState(id="t2", config_id="T-02", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-3",
                config_id="S-03",
                tasks=[TaskState(id="t3", config_id="T-03", status=TaskStatus.PENDING)],
            ),
        ],
    )
    changed = apply_step_progression_decision(run)
    assert changed is True
    assert run.steps[0].completed is True
    assert run.steps[1].completed is True
    assert run.steps[2].completed is False
    assert run.current_step_index == 2


def test_step_progression_stays_on_last_step() -> None:
    """When the last step completes, index stays at len-1."""
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
        ],
    )
    changed = apply_step_progression_decision(run)
    assert changed is True
    assert run.steps[0].completed is True
    assert run.current_step_index == 0  # Can't advance past the last step


def test_step_progression_stops_on_failed_task() -> None:
    """Fail-fast: don't advance past a step containing a failed task."""
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[
                    TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
                    TaskState(id="t2", config_id="T-02", status=TaskStatus.FAILED),
                ],
            ),
            StepState(
                id="step-2",
                config_id="S-02",
                tasks=[TaskState(id="t3", config_id="T-03", status=TaskStatus.PENDING)],
            ),
        ],
    )
    changed = apply_step_progression_decision(run)
    assert changed is True
    assert run.steps[0].completed is True
    assert run.current_step_index == 0  # Stays on step 0, does NOT advance


def test_step_progression_with_false_condition_on_next_step() -> None:
    """When next step's condition is false, it should be skipped and progression continues."""
    from orchestrator.config.models import RoutineConfig, StepCondition, StepConfig, TaskConfig
    from orchestrator.workflow import BufferingEmitter

    # Create a routine with conditional step
    routine = RoutineConfig(
        id="test-routine",
        name="Test",
        steps=[
            StepConfig(
                id="S1",
                title="Step 1",
                tasks=[TaskConfig(id="T1", title="Task 1", task_context="Context")],
            ),
            StepConfig(
                id="S2",
                title="Step 2 (conditional)",
                tasks=[TaskConfig(id="T2", title="Task 2", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S3",
                title="Step 3",
                tasks=[TaskConfig(id="T3", title="Task 3", task_context="Context")],
            ),
        ],
    )

    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                tasks=[TaskState(id="t1", config_id="T1", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-2",
                config_id="S2",
                tasks=[TaskState(id="t2", config_id="T2", status=TaskStatus.PENDING)],
            ),
            StepState(
                id="step-3",
                config_id="S3",
                tasks=[TaskState(id="t3", config_id="T3", status=TaskStatus.PENDING)],
            ),
        ],
    )

    emitter = BufferingEmitter()
    from orchestrator.workflow import DefaultClock

    clock = DefaultClock()
    changed = apply_step_progression_decision(
        run, routine_config=routine, clock=clock, emitter=emitter
    )

    # Step 1 should be completed
    assert run.steps[0].completed is True
    # Step 2 should be skipped and marked completed
    assert run.steps[1].skipped is True
    assert run.steps[1].completed is True
    # Should advance to step 3
    assert run.current_step_index == 2
    assert changed is True

    # Check that a StepSkipped event was emitted for step 2
    from orchestrator.workflow import StepSkipped

    skipped_events = [e for e in emitter.events if isinstance(e, StepSkipped)]
    assert len(skipped_events) == 1
    assert skipped_events[0].step_index == 1
    assert skipped_events[0].step_id == "step-2"


def test_step_progression_multiple_consecutive_false_conditions() -> None:
    """Multiple consecutive false-condition steps should all be skipped in sequence."""
    from orchestrator.config.models import RoutineConfig, StepCondition, StepConfig, TaskConfig
    from orchestrator.workflow import BufferingEmitter, StepSkipped
    from orchestrator.workflow import DefaultClock

    # Create a routine with multiple consecutive conditional steps
    routine = RoutineConfig(
        id="test-routine",
        name="Test",
        steps=[
            StepConfig(
                id="S1",
                title="Step 1",
                tasks=[TaskConfig(id="T1", title="Task 1", task_context="Context")],
            ),
            StepConfig(
                id="S2",
                title="Step 2 (false condition)",
                tasks=[TaskConfig(id="T2", title="Task 2", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S3",
                title="Step 3 (false condition)",
                tasks=[TaskConfig(id="T3", title="Task 3", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S4",
                title="Step 4 (false condition)",
                tasks=[TaskConfig(id="T4", title="Task 4", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S5",
                title="Step 5",
                tasks=[TaskConfig(id="T5", title="Task 5", task_context="Context")],
            ),
        ],
    )

    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[StepState(id=f"step-{i + 1}", config_id=f"S{i + 1}", tasks=[]) for i in range(5)],
    )

    emitter = BufferingEmitter()
    clock = DefaultClock()
    changed = apply_step_progression_decision(
        run, routine_config=routine, clock=clock, emitter=emitter
    )

    # All steps 1-4 should be completed
    for i in range(4):
        assert run.steps[i].completed is True

    # Steps 2-4 should be skipped
    for i in range(1, 4):
        assert run.steps[i].skipped is True

    # Should advance to step 5
    assert run.current_step_index == 4
    assert changed is True

    # Check that StepSkipped events were emitted for steps 2, 3, 4
    skipped_events = [e for e in emitter.events if isinstance(e, StepSkipped)]
    assert len(skipped_events) == 3
    assert [e.step_index for e in skipped_events] == [1, 2, 3]


def test_step_progression_all_steps_skipped() -> None:
    """When all steps have false conditions, they should all be skipped and run completes."""
    from orchestrator.config.models import RoutineConfig, StepCondition, StepConfig, TaskConfig
    from orchestrator.workflow import BufferingEmitter, StepSkipped
    from orchestrator.workflow import DefaultClock

    # Create a routine where all steps have false conditions
    routine = RoutineConfig(
        id="test-routine",
        name="Test",
        steps=[
            StepConfig(
                id="S1",
                title="Step 1",
                tasks=[TaskConfig(id="T1", title="Task 1", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S2",
                title="Step 2",
                tasks=[TaskConfig(id="T2", title="Task 2", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
            StepConfig(
                id="S3",
                title="Step 3",
                tasks=[TaskConfig(id="T3", title="Task 3", task_context="Context")],
                condition=StepCondition(when="false"),
            ),
        ],
    )

    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        current_step_index=0,
        steps=[StepState(id=f"step-{i + 1}", config_id=f"S{i + 1}", tasks=[]) for i in range(3)],
    )

    emitter = BufferingEmitter()
    clock = DefaultClock()
    changed = apply_step_progression_decision(
        run, routine_config=routine, clock=clock, emitter=emitter
    )

    # All steps should be completed
    for i in range(3):
        assert run.steps[i].completed is True

    # All steps should be skipped
    for i in range(3):
        assert run.steps[i].skipped is True

    # current_step_index should advance past the last step
    assert run.current_step_index >= len(run.steps)
    assert changed is True

    # Check that StepSkipped events were emitted for all steps
    skipped_events = [e for e in emitter.events if isinstance(e, StepSkipped)]
    assert len(skipped_events) == 3
    assert [e.step_index for e in skipped_events] == [0, 1, 2]


# --- apply_run_completion_decision ---


def test_run_fails_fast_on_step_with_failure() -> None:
    """Fail-fast: run transitions to FAILED when a completed step has a failed task,
    even if later steps are incomplete."""
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[
                    TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
                    TaskState(id="t2", config_id="T-02", status=TaskStatus.FAILED),
                ],
            ),
            StepState(
                id="step-2",
                config_id="S-02",
                completed=False,
                tasks=[TaskState(id="t3", config_id="T-03", status=TaskStatus.PENDING)],
            ),
        ],
    )
    result = apply_run_completion_decision(run, NOW)
    assert result == RunStatus.FAILED
    assert run.status == RunStatus.FAILED
    assert run.completed_at == NOW


# --- apply_run_completion_decision ---


def test_run_completes_when_all_steps_done() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
        ],
    )
    result = apply_run_completion_decision(run, NOW)
    assert result == RunStatus.COMPLETED
    assert run.status == RunStatus.COMPLETED
    assert run.completed_at == NOW


def test_run_fails_when_any_task_failed() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[
                    TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED),
                    TaskState(id="t2", config_id="T-02", status=TaskStatus.FAILED),
                ],
            ),
        ],
    )
    result = apply_run_completion_decision(run, NOW)
    assert result == RunStatus.FAILED
    assert run.status == RunStatus.FAILED
    assert run.completed_at == NOW


def test_run_no_completion_if_step_incomplete() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-2",
                config_id="S-02",
                completed=False,
                tasks=[TaskState(id="t2", config_id="T-02", status=TaskStatus.BUILDING)],
            ),
        ],
    )
    result = apply_run_completion_decision(run, NOW)
    assert result is None
    assert run.status == RunStatus.ACTIVE


def test_run_no_completion_if_not_active() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.PAUSED,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[TaskState(id="t1", config_id="T-01", status=TaskStatus.COMPLETED)],
            ),
        ],
    )
    result = apply_run_completion_decision(run, NOW)
    assert result is None
    assert run.status == RunStatus.PAUSED


def test_run_completion_decision_preserves_input() -> None:
    run = Run(
        id="run-pure",
        repo_name="test",
        status=RunStatus.ACTIVE,
        steps=[StepState(id="step", config_id="S", completed=True, tasks=[])],
    )
    before = run.model_dump_json()

    first = decide_run_completion(run)
    second = decide_run_completion(run)

    assert first == second
    assert first.action is not None
    assert run.model_dump_json() == before
