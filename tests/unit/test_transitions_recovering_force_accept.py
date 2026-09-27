"""Unit tests for apply_to_recovering_decision and apply_force_accept_decision."""

from datetime import datetime

from orchestrator.config import RunStatus, TaskStatus
from orchestrator.state.models import Attempt, TaskState
from orchestrator.workflow import (
    LegacyRunAction,
    TaskAction,
    TaskDecisionContext,
    decide_task_transition,
)
from tests.legacy_decision_helpers import apply_force_accept_decision, apply_to_recovering_decision

NOW = datetime(2026, 1, 1, 12, 0, 0)
EARLIER = datetime(2026, 1, 1, 11, 0, 0)


def make_task(status: TaskStatus) -> TaskState:
    return TaskState(id="t-1", config_id="T-01", status=status)


def make_attempt(completed_at: datetime | None = None) -> Attempt:
    return Attempt(attempt_num=1, started_at=NOW, completed_at=completed_at)


class TestTransitionToRecovering:
    def test_valid_from_verifying(self) -> None:
        task = make_task(TaskStatus.VERIFYING)
        result = apply_to_recovering_decision(task, "scripts crashed")
        assert result.success is True
        assert result.new_status == TaskStatus.RECOVERING
        assert task.status == TaskStatus.RECOVERING

    def test_stores_failure_reason_in_last_attempt(self) -> None:
        task = make_task(TaskStatus.VERIFYING)
        task.attempts.append(make_attempt())
        apply_to_recovering_decision(task, "max attempts exceeded")
        assert task.attempts[-1].verifier_comment == "max attempts exceeded"

    def test_invalid_from_building(self) -> None:
        task = make_task(TaskStatus.BUILDING)
        result = apply_to_recovering_decision(task, "irrelevant")
        assert result.success is False
        assert result.new_status == TaskStatus.BUILDING
        assert result.error is not None
        assert "building" in result.error.lower()

    def test_invalid_from_pending(self) -> None:
        task = make_task(TaskStatus.PENDING)
        result = apply_to_recovering_decision(task, "irrelevant")
        assert result.success is False

    def test_invalid_from_completed(self) -> None:
        task = make_task(TaskStatus.COMPLETED)
        result = apply_to_recovering_decision(task, "irrelevant")
        assert result.success is False

    def test_no_attempts_transitions_successfully(self) -> None:
        """failure_reason is silently not stored when there are no attempts."""
        task = make_task(TaskStatus.VERIFYING)
        assert len(task.attempts) == 0
        result = apply_to_recovering_decision(task, "some reason")
        assert result.success is True
        assert task.status == TaskStatus.RECOVERING


class TestTransitionForceAccept:
    def test_policy_owns_failed_run_reopen_consequence(self) -> None:
        task = make_task(TaskStatus.FAILED)

        decision = decide_task_transition(
            task,
            TaskAction.FORCE_ACCEPT,
            TaskDecisionContext(now=NOW, run_status=RunStatus.FAILED),
        )

        assert decision.run_action == LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT

    def test_policy_rejects_force_accept_of_nonfailed_task_in_failed_run(self) -> None:
        decision = decide_task_transition(
            make_task(TaskStatus.BUILDING),
            TaskAction.FORCE_ACCEPT,
            TaskDecisionContext(now=NOW, run_status=RunStatus.FAILED),
        )

        assert decision.accepted is False
        assert decision.run_action is None
        assert decision.task.status == TaskStatus.BUILDING

    def test_valid_from_failed(self) -> None:
        task = make_task(TaskStatus.FAILED)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is True
        assert result.new_status == TaskStatus.COMPLETED
        assert task.status == TaskStatus.COMPLETED

    def test_valid_from_building(self) -> None:
        task = make_task(TaskStatus.BUILDING)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is True
        assert task.status == TaskStatus.COMPLETED

    def test_valid_from_verifying(self) -> None:
        task = make_task(TaskStatus.VERIFYING)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is True
        assert task.status == TaskStatus.COMPLETED

    def test_sets_outcome_passed(self) -> None:
        task = make_task(TaskStatus.FAILED)
        task.attempts.append(make_attempt())
        apply_force_accept_decision(task, NOW)
        assert task.attempts[-1].outcome == "passed"

    def test_sets_completed_at(self) -> None:
        task = make_task(TaskStatus.FAILED)
        task.attempts.append(make_attempt(completed_at=None))
        apply_force_accept_decision(task, NOW)
        assert task.attempts[-1].completed_at == NOW

    def test_does_not_overwrite_existing_completed_at(self) -> None:
        task = make_task(TaskStatus.FAILED)
        task.attempts.append(make_attempt(completed_at=EARLIER))
        apply_force_accept_decision(task, NOW)
        assert task.attempts[-1].completed_at == EARLIER

    def test_invalid_from_pending(self) -> None:
        task = make_task(TaskStatus.PENDING)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is False
        assert result.new_status == TaskStatus.PENDING
        assert result.error is not None

    def test_invalid_from_completed(self) -> None:
        task = make_task(TaskStatus.COMPLETED)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is False

    def test_invalid_from_recovering(self) -> None:
        task = make_task(TaskStatus.RECOVERING)
        result = apply_force_accept_decision(task, NOW)
        assert result.success is False
