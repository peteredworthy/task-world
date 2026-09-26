"""Unit tests for FAN_OUT_RUNNING transitions and step completion with children."""

from datetime import datetime, timezone

from orchestrator.config import RunStatus, TaskStatus
from orchestrator.state.models import StepState, TaskState
from orchestrator.workflow import (
    TaskAction,
    TaskDecisionContext,
    decide_start_fan_out_parent,
    decide_task_transition,
    is_step_complete,
    step_has_failure,
)


class TestFanOutRunningTransitions:
    def test_fan_out_running_to_verifying(self) -> None:
        task = TaskState(id="parent", config_id="T", status=TaskStatus.FAN_OUT_RUNNING)
        decision = decide_task_transition(
            task,
            TaskAction.FAN_OUT_VERIFY,
            TaskDecisionContext(
                now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                fan_out_all_passed=True,
                fan_out_children_terminal=True,
            ),
        )
        assert decision.accepted and decision.task.status == TaskStatus.VERIFYING

    def test_fan_out_running_to_completed(self) -> None:
        task = TaskState(
            id="parent",
            config_id="T",
            status=TaskStatus.FAN_OUT_RUNNING,
            has_verification=False,
        )
        decision = decide_task_transition(
            task,
            TaskAction.FAN_OUT_COMPLETE,
            TaskDecisionContext(
                now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                fan_out_all_passed=True,
                fan_out_children_terminal=True,
            ),
        )
        assert decision.accepted and decision.task.status == TaskStatus.COMPLETED

    def test_fan_out_running_to_failed(self) -> None:
        task = TaskState(id="parent", config_id="T", status=TaskStatus.FAN_OUT_RUNNING)
        decision = decide_task_transition(
            task,
            TaskAction.FAN_OUT_COMPLETE,
            TaskDecisionContext(
                now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                fan_out_all_passed=False,
                fan_out_children_terminal=True,
            ),
        )
        assert decision.accepted and decision.task.status == TaskStatus.FAILED

    def test_pending_to_fan_out_running(self) -> None:
        assert decide_start_fan_out_parent(
            RunStatus.ACTIVE, TaskStatus.PENDING, is_fan_out_parent=True
        ).accepted
        assert not decide_start_fan_out_parent(
            RunStatus.FAILED, TaskStatus.PENDING, is_fan_out_parent=True
        ).accepted


class TestStepCompleteSkipsChildren:
    def test_is_step_complete_skips_children(self) -> None:
        """Step completion should only consider top-level (non-child) tasks.

        A step with a parent task in COMPLETED and child tasks in PENDING
        should be considered complete because children are managed by the
        fan-out executor.
        """
        parent = TaskState(
            id="parent-1",
            config_id="T-02",
            status=TaskStatus.COMPLETED,
            parent_task_id=None,
        )
        child1 = TaskState(
            id="child-1",
            config_id="T-02_fan_0",
            status=TaskStatus.PENDING,
            parent_task_id="parent-1",
            fan_out_index=0,
        )
        child2 = TaskState(
            id="child-2",
            config_id="T-02_fan_1",
            status=TaskStatus.PENDING,
            parent_task_id="parent-1",
            fan_out_index=1,
        )
        step = StepState(
            id="step-1",
            config_id="S-02",
            tasks=[parent, child1, child2],
        )
        assert is_step_complete(step) is True

    def test_step_has_failure_skips_children(self) -> None:
        """step_has_failure should only consider top-level (non-child) tasks.

        A step where a child has FAILED but the parent is still FAN_OUT_RUNNING
        should NOT be reported as a step-level failure because the parent
        is still managing execution.
        """
        parent = TaskState(
            id="parent-1",
            config_id="T-02",
            status=TaskStatus.FAN_OUT_RUNNING,
            parent_task_id=None,
        )
        child_failed = TaskState(
            id="child-1",
            config_id="T-02_fan_0",
            status=TaskStatus.FAILED,
            parent_task_id="parent-1",
            fan_out_index=0,
        )
        child_ok = TaskState(
            id="child-2",
            config_id="T-02_fan_1",
            status=TaskStatus.COMPLETED,
            parent_task_id="parent-1",
            fan_out_index=1,
        )
        step = StepState(
            id="step-1",
            config_id="S-02",
            tasks=[parent, child_failed, child_ok],
        )
        # Parent is FAN_OUT_RUNNING (non-terminal), so step is not complete
        assert is_step_complete(step) is False
        # Even though a child failed, only top-level tasks count for step failure
        assert step_has_failure(step) is False

    def test_is_step_complete_fan_out_running_not_terminal(self) -> None:
        """FAN_OUT_RUNNING is non-terminal -- a step with only a FAN_OUT_RUNNING
        parent should NOT be considered complete."""
        parent = TaskState(
            id="parent-1",
            config_id="T-02",
            status=TaskStatus.FAN_OUT_RUNNING,
            parent_task_id=None,
        )
        step = StepState(
            id="step-1",
            config_id="S-02",
            tasks=[parent],
        )
        assert is_step_complete(step) is False
