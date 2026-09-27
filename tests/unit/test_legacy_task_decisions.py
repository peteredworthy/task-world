"""Pure legacy task policy decisions, independent of application adapters."""

from datetime import datetime, timezone
from typing import Literal

import pytest

from orchestrator.config import ChecklistStatus, Priority, RunStatus, TaskStatus
from orchestrator.state.models import Attempt, ChecklistItem, TaskState
from orchestrator.workflow import (
    FanOutExpansionFacts,
    TaskAction,
    TaskDecisionContext,
    decide_fan_out_expansion,
    decide_task_transition,
    legacy_task_event_from_decision,
    task_reverted_event_from_decision,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _expandable_fan_out_facts(**updates: object) -> FanOutExpansionFacts:
    return FanOutExpansionFacts(
        execution_mode="legacy",
        run_status=RunStatus.ACTIVE,
        parent_status=TaskStatus.PENDING,
        parent_is_root=True,
        step_matches=True,
        has_routine=True,
        has_fan_out_config=True,
        has_worktree=True,
        proposed_child_ids=("child-1",),
    ).model_copy(update=updates)


def test_fan_out_expansion_owner_returns_normal_and_duplicate_results() -> None:
    normal = decide_fan_out_expansion(_expandable_fan_out_facts())
    duplicate = decide_fan_out_expansion(
        _expandable_fan_out_facts(existing_child_ids=("persisted-child",))
    )
    accepted_empty = decide_fan_out_expansion(
        _expandable_fan_out_facts(
            has_accepted_expansion=True,
            existing_child_ids=(),
            proposed_child_ids=("late-child",),
        )
    )

    assert normal.accepted and not normal.no_op
    assert normal.child_ids == ("child-1",)
    assert duplicate.accepted and duplicate.no_op
    assert duplicate.child_ids == ("persisted-child",)
    assert accepted_empty.accepted and accepted_empty.no_op
    assert accepted_empty.child_ids == ()


@pytest.mark.parametrize("status", list(RunStatus))
def test_fan_out_expansion_owner_covers_every_run_status(status: RunStatus) -> None:
    decision = decide_fan_out_expansion(_expandable_fan_out_facts(run_status=status))

    if status == RunStatus.ACTIVE:
        assert decision.accepted
    else:
        assert not decision.accepted
        assert decision.reason == "fan-out expansion requires active run"


@pytest.mark.parametrize("status", list(TaskStatus))
def test_fan_out_expansion_owner_covers_every_parent_status(status: TaskStatus) -> None:
    decision = decide_fan_out_expansion(_expandable_fan_out_facts(parent_status=status))

    if status in {TaskStatus.PENDING, TaskStatus.BUILDING, TaskStatus.FAN_OUT_RUNNING}:
        assert decision.accepted
    else:
        assert not decision.accepted
        assert decision.reason == "fan-out parent is not expandable"


@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ({"execution_mode": "graph"}, "fan-out expansion requires legacy"),
        ({"parent_is_root": False}, "invalid fan-out parent"),
        ({"step_matches": False}, "invalid fan-out parent"),
        ({"has_routine": False}, "fan-out configuration is required"),
        ({"has_fan_out_config": False}, "fan-out configuration is required"),
        ({"has_worktree": False}, "fan-out worktree is required"),
        ({"proposed_child_ids": ("",)}, "invalid or duplicate children"),
        ({"proposed_child_ids": ("child-1", "child-1")}, "invalid or duplicate children"),
        ({"colliding_child_ids": ("child-1",)}, "invalid or duplicate children"),
    ],
)
def test_fan_out_expansion_owner_rejects_invalid_facts(
    updates: dict[str, object], reason: str
) -> None:
    decision = decide_fan_out_expansion(_expandable_fan_out_facts(**updates))

    assert not decision.accepted
    assert decision.reason == reason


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
    if action == TaskAction.SUBMIT_FOR_VERIFICATION:
        task.current_attempt = 1
        task.attempts = [Attempt(id="attempt-1", attempt_num=1, started_at=NOW)]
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


@pytest.mark.parametrize("status", [TaskStatus.COMPLETED, TaskStatus.FAILED])
def test_complete_verification_duplicate_delivery_is_owner_decided(status: TaskStatus) -> None:
    task = TaskState(id="task-1", config_id="T1", status=status)

    ordinary = decide_task_transition(
        task,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=NOW, new_attempt_id="attempt-2"),
    )
    duplicate = decide_task_transition(
        task,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=NOW, duplicate_delivery=True),
    )

    assert not ordinary.accepted
    assert ordinary.reason == f"Cannot complete verification from {status.value}"
    assert duplicate.accepted
    assert duplicate.no_op
    assert duplicate.result.no_op
    assert duplicate.result.new_status == status
    assert duplicate.task == task


def test_submission_duplicate_and_preview_are_owner_decided() -> None:
    verifying = TaskState(id="task-1", config_id="T1", status=TaskStatus.VERIFYING)
    ordinary = decide_task_transition(
        verifying,
        TaskAction.SUBMIT_FOR_VERIFICATION,
        TaskDecisionContext(now=NOW),
    )
    duplicate = decide_task_transition(
        verifying,
        TaskAction.SUBMIT_FOR_VERIFICATION,
        TaskDecisionContext(now=NOW, duplicate_delivery=True),
    )
    building = TaskState(
        id="task-2",
        config_id="T2",
        status=TaskStatus.BUILDING,
        current_attempt=1,
        attempts=[Attempt(id="attempt-1", attempt_num=1, started_at=NOW)],
        checklist=[
            ChecklistItem(
                req_id="R1",
                desc="done",
                priority=Priority.CRITICAL,
                status=ChecklistStatus.DONE,
            )
        ],
    )
    preview = decide_task_transition(
        building,
        TaskAction.SUBMIT_FOR_VERIFICATION,
        TaskDecisionContext(now=NOW, preview=True),
    )

    assert not ordinary.accepted
    assert duplicate.accepted and duplicate.no_op
    assert duplicate.result.new_status == TaskStatus.VERIFYING
    assert preview.accepted and preview.no_op
    assert preview.result.new_status == TaskStatus.BUILDING
    assert preview.task == building


def test_verification_preview_is_owner_decided() -> None:
    verifying = TaskState(
        id="task-1",
        config_id="T1",
        status=TaskStatus.VERIFYING,
        current_attempt=1,
        attempts=[Attempt(id="attempt-1", attempt_num=1)],
    )
    preview = decide_task_transition(
        verifying,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=NOW, preview=True),
    )

    assert preview.accepted and preview.no_op
    assert preview.result.new_status == TaskStatus.VERIFYING
    assert preview.task == verifying


@pytest.mark.parametrize(
    "status",
    [TaskStatus.PENDING, TaskStatus.BUILDING, TaskStatus.VERIFYING],
)
def test_complete_verification_rejects_empty_attempt_evidence(status: TaskStatus) -> None:
    task = TaskState(id="task-empty", config_id="T1", status=status)

    decision = decide_task_transition(
        task,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(now=NOW, duplicate_delivery=True, preview=True),
    )

    assert not decision.accepted
    assert decision.reason == "verification attempt evidence is required"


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


def test_fan_out_child_start_admission_and_duplicate_are_owner_decided() -> None:
    pending = TaskState(
        id="child-1",
        config_id="T-child",
        parent_task_id="parent-1",
        status=TaskStatus.PENDING,
    )
    context = TaskDecisionContext(
        now=NOW,
        new_attempt_id="attempt-1",
        duplicate_delivery=True,
        fan_out_child_admission=True,
        run_status=RunStatus.ACTIVE,
        run_execution_mode="legacy",
    )
    started = decide_task_transition(pending, TaskAction.START_BUILDING, context)
    duplicate = decide_task_transition(started.task, TaskAction.START_BUILDING, context)

    assert started.accepted and not started.no_op
    assert started.task.status == TaskStatus.BUILDING
    assert duplicate.accepted and duplicate.no_op
    assert duplicate.result.no_op
    assert duplicate.task == started.task

    paused = decide_task_transition(
        pending,
        TaskAction.START_BUILDING,
        context.model_copy(update={"run_status": RunStatus.PAUSED}),
    )
    ordinary = decide_task_transition(
        pending.model_copy(update={"parent_task_id": None}),
        TaskAction.START_BUILDING,
        context,
    )
    graph = decide_task_transition(
        pending,
        TaskAction.START_BUILDING,
        context.model_copy(update={"run_execution_mode": "graph"}),
    )
    assert not paused.accepted and paused.reason == "fan-out child start requires an active run"
    assert not ordinary.accepted and ordinary.reason == "fan-out child role is required"
    assert not graph.accepted and graph.reason == "fan-out child start requires legacy execution"


@pytest.mark.parametrize("status", list(TaskStatus))
def test_fan_out_child_start_owner_covers_every_task_status(status: TaskStatus) -> None:
    task = TaskState(
        id="child-1",
        config_id="T-child",
        parent_task_id="parent-1",
        status=status,
    )
    decision = decide_task_transition(
        task,
        TaskAction.START_BUILDING,
        TaskDecisionContext(
            now=NOW,
            new_attempt_id="attempt-1",
            duplicate_delivery=True,
            fan_out_child_admission=True,
            run_status=RunStatus.ACTIVE,
            run_execution_mode="legacy",
        ),
    )

    if status == TaskStatus.PENDING:
        assert decision.accepted and not decision.no_op
        assert decision.task.status == TaskStatus.BUILDING
    elif status == TaskStatus.BUILDING:
        assert decision.accepted and decision.no_op
        assert decision.task == task
    else:
        assert not decision.accepted
        assert decision.reason == "fan-out child start requires a pending child"
        assert decision.task == task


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
