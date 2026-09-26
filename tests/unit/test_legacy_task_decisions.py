"""Pure legacy task policy decisions, independent of application adapters."""

from datetime import datetime, timezone
from typing import Literal

import pytest

from orchestrator.config import ChecklistStatus, Priority, TaskStatus
from orchestrator.state.models import Attempt, ChecklistItem, TaskState
from orchestrator.workflow import (
    TaskAction,
    TaskDecisionContext,
    decide_task_transition,
    legacy_task_event_from_decision,
    task_reverted_event_from_decision,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("action", "initial", "expected"),
    [
        (TaskAction.START_BUILDING, TaskStatus.PENDING, TaskStatus.BUILDING),
        (TaskAction.SUBMIT_FOR_VERIFICATION, TaskStatus.BUILDING, TaskStatus.VERIFYING),
        (TaskAction.REQUEST_APPROVAL, TaskStatus.VERIFYING, TaskStatus.PENDING_USER_ACTION),
        (TaskAction.REQUEST_CLARIFICATION, TaskStatus.BUILDING, TaskStatus.PENDING_USER_ACTION),
        (TaskAction.RECOVER, TaskStatus.VERIFYING, TaskStatus.RECOVERING),
    ],
)
def test_task_decision_is_pure_and_repeatable(
    action: TaskAction, initial: TaskStatus, expected: TaskStatus
) -> None:
    task = TaskState(
        id="task-1",
        config_id="T1",
        status=initial,
        checklist=[
            ChecklistItem(
                req_id="R1",
                desc="Ready",
                priority=Priority.CRITICAL,
                status=ChecklistStatus.DONE,
            )
        ],
    )
    original = task.model_copy(deep=True)
    context = TaskDecisionContext(
        now=NOW,
        request_id="clarification-1",
        failure_reason="probe",
        new_attempt_id="attempt-1",
    )

    first = decide_task_transition(task, action, context)
    second = decide_task_transition(task, action, context)

    assert first.accepted
    assert first.task.status == expected
    assert first == second
    assert task == original
    assert first.task is not task


def test_approval_requires_the_matching_pending_action() -> None:
    task = TaskState(
        id="task-1",
        config_id="T1",
        status=TaskStatus.PENDING_USER_ACTION,
        pending_action_type="clarification",
        attempts=[Attempt(attempt_num=1, started_at=NOW)],
        current_attempt=1,
    )
    original = task.model_copy(deep=True)

    decision = decide_task_transition(task, TaskAction.APPROVE, TaskDecisionContext(now=NOW))

    assert not decision.accepted
    assert "approval" in (decision.reason or "")
    assert task == original


def test_task_status_fact_requires_accepted_decision_for_same_task() -> None:
    task = TaskState(id="task-1", config_id="T1", status=TaskStatus.PENDING)
    accepted = decide_task_transition(
        task,
        TaskAction.START_BUILDING,
        TaskDecisionContext(now=NOW, new_attempt_id="attempt-1"),
    )

    event = legacy_task_event_from_decision("run-1", task, accepted, NOW)

    assert event.old_status == TaskStatus.PENDING
    assert event.new_status == TaskStatus.BUILDING
    assert event.task_id == task.id
    with pytest.raises(ValueError, match="accepted decision"):
        legacy_task_event_from_decision(
            "run-1",
            TaskState(id="other-task", config_id="T2"),
            accepted,
            NOW,
        )


@pytest.mark.parametrize(
    ("action", "expected_status", "expected_outcome"),
    [
        (TaskAction.RECOVERY_SKIP, TaskStatus.COMPLETED, "skipped"),
        (TaskAction.RECOVERY_ABANDON, TaskStatus.FAILED, "failed"),
    ],
)
def test_recovery_resolution_is_pure_and_requires_recovering(
    action: TaskAction, expected_status: TaskStatus, expected_outcome: str
) -> None:
    task = TaskState(
        id="task-1",
        config_id="T1",
        status=TaskStatus.RECOVERING,
        attempts=[Attempt(id="attempt-1", attempt_num=1, started_at=NOW)],
        current_attempt=1,
    )
    original = task.model_copy(deep=True)

    decision = decide_task_transition(
        task, action, TaskDecisionContext(now=NOW, notes="Recovery reviewed")
    )

    assert decision.accepted
    assert decision.task.status == expected_status
    assert decision.task.attempts[-1].outcome == expected_outcome
    assert decision.task.attempts[-1].verifier_comment == "Recovery reviewed"
    assert task == original

    task.status = TaskStatus.BUILDING
    assert not decide_task_transition(
        task, action, TaskDecisionContext(now=NOW, notes="Recovery reviewed")
    ).accepted


@pytest.mark.parametrize(
    ("all_passed", "expected"),
    [(True, TaskStatus.COMPLETED), (False, TaskStatus.FAILED)],
)
def test_fan_out_terminal_decision_requires_child_evidence(
    all_passed: bool, expected: TaskStatus
) -> None:
    task = TaskState(
        id="parent-1",
        config_id="T1",
        status=TaskStatus.FAN_OUT_RUNNING,
        has_verification=False,
    )
    context = TaskDecisionContext(
        now=NOW, fan_out_all_passed=all_passed, fan_out_children_terminal=True
    )

    decision = decide_task_transition(task, TaskAction.FAN_OUT_COMPLETE, context)

    assert decision.accepted
    assert decision.task.status == expected
    assert task.status == TaskStatus.FAN_OUT_RUNNING
    assert not decide_task_transition(
        task,
        TaskAction.FAN_OUT_COMPLETE,
        TaskDecisionContext(now=NOW, fan_out_all_passed=all_passed),
    ).accepted


def test_fan_out_verification_requires_successful_terminal_children() -> None:
    task = TaskState(id="parent-1", config_id="T1", status=TaskStatus.FAN_OUT_RUNNING)
    evidence = TaskDecisionContext(now=NOW, fan_out_all_passed=True, fan_out_children_terminal=True)

    decision = decide_task_transition(task, TaskAction.FAN_OUT_VERIFY, evidence)

    assert decision.accepted
    assert decision.task.status == TaskStatus.VERIFYING
    assert task.status == TaskStatus.FAN_OUT_RUNNING
    assert not decide_task_transition(
        task,
        TaskAction.FAN_OUT_VERIFY,
        TaskDecisionContext(now=NOW, fan_out_all_passed=False, fan_out_children_terminal=True),
    ).accepted
    assert not decide_task_transition(
        task,
        TaskAction.FAN_OUT_VERIFY,
        TaskDecisionContext(now=NOW, fan_out_all_passed=True),
    ).accepted


def test_fan_out_parent_verification_configuration_controls_target() -> None:
    evidence = TaskDecisionContext(now=NOW, fan_out_all_passed=True, fan_out_children_terminal=True)
    verified = TaskState(id="with-verifier", config_id="T1", status=TaskStatus.FAN_OUT_RUNNING)
    unverified = TaskState(
        id="without-verifier",
        config_id="T2",
        status=TaskStatus.FAN_OUT_RUNNING,
        has_verification=False,
    )

    assert not decide_task_transition(verified, TaskAction.FAN_OUT_COMPLETE, evidence).accepted
    assert not decide_task_transition(unverified, TaskAction.FAN_OUT_VERIFY, evidence).accepted
    completion = decide_task_transition(unverified, TaskAction.FAN_OUT_COMPLETE, evidence)
    assert completion.accepted and completion.task.status == TaskStatus.COMPLETED
    duplicate = decide_task_transition(completion.task, TaskAction.FAN_OUT_COMPLETE, evidence)
    assert duplicate.accepted and duplicate.no_op
    with pytest.raises(ValueError, match="accepted decision"):
        legacy_task_event_from_decision("run-1", completion.task, duplicate, NOW)


@pytest.mark.parametrize("phase", [TaskStatus.BUILDING, TaskStatus.VERIFYING])
def test_revert_phase_start_uses_pure_phase_specific_reset(phase: TaskStatus) -> None:
    task = TaskState(
        id="task-1",
        config_id="T1",
        status=phase,
        attempts=[Attempt(id="old", attempt_num=1, started_at=NOW, start_commit="abc")],
        current_attempt=1,
        checklist=[
            ChecklistItem(
                req_id="R1",
                desc="Ready",
                priority=Priority.EXPECTED,
                status=ChecklistStatus.DONE,
                note="builder note",
                grade="pass",
                grade_reason="verified",
            )
        ],
    )
    original = task.model_copy(deep=True)
    context = TaskDecisionContext(now=NOW, new_attempt_id="new")

    first = decide_task_transition(task, TaskAction.REVERT_PHASE_START, context)
    second = decide_task_transition(task, TaskAction.REVERT_PHASE_START, context)

    assert first == second
    assert first.accepted
    assert task == original
    assert first.task.status == phase
    assert first.task.attempts[0].outcome == "reverted"
    assert first.task.attempts[-1].id == "new"
    assert first.task.current_attempt == 2
    event = task_reverted_event_from_decision("run-1", task, first, NOW)
    assert event.reverted_from_status == phase
    assert event.task_snapshot["current_attempt"] == 2
    with pytest.raises(ValueError, match="accepted phase-start decision"):
        task_reverted_event_from_decision(
            "run-1", TaskState(id="different", config_id="T2"), first, NOW
        )
    if phase == TaskStatus.BUILDING:
        assert first.task.attempts[-1].start_commit == "abc"
        assert first.task.checklist[0].status == ChecklistStatus.OPEN
        assert first.task.checklist[0].note is None
    else:
        assert first.task.checklist[0].status == ChecklistStatus.DONE
        assert first.task.checklist[0].note == "builder note"
        assert first.task.checklist[0].grade is None
        assert first.task.checklist[0].grade_reason is None

    assert not decide_task_transition(
        task,
        TaskAction.REVERT_PHASE_START,
        TaskDecisionContext(now=NOW),
    ).accepted


@pytest.mark.parametrize(
    ("action", "outcome", "expected"),
    [
        (TaskAction.FAN_OUT_CHILD_SUCCEEDED, "passed", TaskStatus.COMPLETED),
        (TaskAction.FAN_OUT_CHILD_FAILED, "failed", TaskStatus.FAILED),
    ],
)
def test_fan_out_child_terminal_decision_requires_outcome_evidence(
    action: TaskAction, outcome: Literal["passed", "failed"], expected: TaskStatus
) -> None:
    child = TaskState(
        id="child-1",
        config_id="T-child",
        parent_task_id="parent-1",
        status=TaskStatus.BUILDING,
        attempts=[Attempt(id="attempt-1", attempt_num=1, started_at=NOW)],
        current_attempt=1,
    )
    original = child.model_copy(deep=True)
    context = TaskDecisionContext(now=NOW, child_outcome=outcome)

    first = decide_task_transition(child, action, context)

    assert first.accepted
    assert first.task.status == expected
    assert first.task.attempts[-1].outcome == outcome
    assert child == original
    assert decide_task_transition(child, action, context) == first
    assert not decide_task_transition(child, action, TaskDecisionContext(now=NOW)).accepted
    assert not decide_task_transition(
        child.model_copy(update={"parent_task_id": None}), action, context
    ).accepted
    assert not decide_task_transition(
        child.model_copy(update={"attempts": []}), action, context
    ).accepted


@pytest.mark.parametrize(
    ("action", "exit_code", "expected"),
    [
        (TaskAction.SCRIPT_SUCCEEDED, 0, TaskStatus.COMPLETED),
        (TaskAction.SCRIPT_FAILED, 7, TaskStatus.FAILED),
    ],
)
def test_script_result_requires_matching_exit_evidence(
    action: TaskAction, exit_code: int, expected: TaskStatus
) -> None:
    task = TaskState(
        id="script-1",
        config_id="T1",
        status=TaskStatus.BUILDING,
        attempts=[Attempt(id="attempt-1", attempt_num=1, started_at=NOW)],
        current_attempt=1,
    )
    original = task.model_copy(deep=True)

    decision = decide_task_transition(
        task,
        action,
        TaskDecisionContext(now=NOW, script_exit_code=exit_code, script_output="output"),
    )

    assert decision.accepted
    assert decision.task.status == expected
    assert decision.task.attempts[-1].agent_output == "output"
    assert task == original
    assert not decide_task_transition(
        task, action, TaskDecisionContext(now=NOW, script_exit_code=None)
    ).accepted
