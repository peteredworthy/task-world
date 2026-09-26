"""Pure run prerequisites for task lifecycle actions."""

import pytest

from orchestrator.config import RunStatus
from orchestrator.workflow import LegacyTaskRunAction, decide_legacy_task_run_admission


@pytest.mark.parametrize(
    ("action", "allowed"),
    [
        (LegacyTaskRunAction.START_ATTEMPT, {RunStatus.ACTIVE}),
        (LegacyTaskRunAction.EXECUTE_SCRIPT, {RunStatus.ACTIVE}),
        (
            LegacyTaskRunAction.SUBMIT_FOR_VERIFICATION,
            {RunStatus.ACTIVE, RunStatus.STOPPING},
        ),
        (LegacyTaskRunAction.CHECK_SUBMISSION, {RunStatus.ACTIVE, RunStatus.STOPPING}),
        (LegacyTaskRunAction.APPLY_SUBMISSION, {RunStatus.ACTIVE, RunStatus.STOPPING}),
        (
            LegacyTaskRunAction.CHECK_VERIFICATION,
            {RunStatus.ACTIVE, RunStatus.STOPPING, RunStatus.PAUSED},
        ),
        (
            LegacyTaskRunAction.COMPLETE_VERIFICATION,
            {RunStatus.ACTIVE, RunStatus.STOPPING, RunStatus.PAUSED},
        ),
        (LegacyTaskRunAction.REVERT_PHASE, {RunStatus.PAUSED}),
        (LegacyTaskRunAction.REQUEST_CLARIFICATION, {RunStatus.ACTIVE}),
        (
            LegacyTaskRunAction.RESPOND_CLARIFICATION,
            {RunStatus.ACTIVE, RunStatus.PAUSED},
        ),
        (LegacyTaskRunAction.DECIDE_APPROVAL, {RunStatus.ACTIVE, RunStatus.PAUSED}),
        (
            LegacyTaskRunAction.FORCE_ACCEPT,
            {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.FAILED},
        ),
        (
            LegacyTaskRunAction.TRIGGER_RECOVERY,
            {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.FAILED},
        ),
        (
            LegacyTaskRunAction.COMPLETE_RECOVERY_RETRY,
            {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.FAILED},
        ),
        (
            LegacyTaskRunAction.COMPLETE_RECOVERY_SKIP,
            {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.FAILED},
        ),
        (
            LegacyTaskRunAction.COMPLETE_RECOVERY_ABANDON,
            {RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.FAILED},
        ),
    ],
)
def test_legacy_task_action_run_admission(
    action: LegacyTaskRunAction, allowed: set[RunStatus]
) -> None:
    for status in RunStatus:
        first = decide_legacy_task_run_admission(status, action)
        second = decide_legacy_task_run_admission(status, action)
        assert first == second
        assert first.accepted is (status in allowed)
        assert (first.reason is None) is (status in allowed)
