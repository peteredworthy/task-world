"""Pure legacy run and manual-gate decisions."""

from datetime import datetime, timezone

import pytest

from orchestrator.config import RunStatus, RoutineSource
from orchestrator.state import Run
from orchestrator.workflow.legacy_policy import (
    LegacyActivityDeliveryAction,
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    LegacyRecoveryObservation,
    LegacyRuntimeObservation,
    LegacyStepFacts,
    ManualGateFacts,
    ManualSkipContinuationFacts,
    ManualSkipContinuationIdentity,
    available_legacy_run_actions,
    decide_legacy_run,
    decide_legacy_recovery_consequence,
    decide_legacy_runtime_observation,
    decide_legacy_run_request,
    decide_legacy_run_request_availability,
    decide_legacy_activity_delivery,
    decide_legacy_executor_entry,
    decide_manual_gate_skip,
    decide_manual_skip_continuation_delivery,
)


NOW = datetime(2026, 9, 25, tzinfo=timezone.utc)


def test_manual_skip_delivery_requires_the_same_active_progression() -> None:
    identity = ManualSkipContinuationIdentity(
        run_id="run",
        skipped_step_id="gate",
        skipped_step_index=1,
        accepted_progression_id="accepted-batch",
        expected_current_step_index=2,
    )
    current = ManualSkipContinuationFacts(
        status=RunStatus.ACTIVE,
        pause_reason=None,
        current_step_index=2,
        skipped_step_id="gate",
        skipped_step_index=1,
        skipped_step_accepted=True,
        accepted_progression_id="accepted-batch",
        executable_runner=True,
    )
    assert decide_manual_skip_continuation_delivery(current, identity).rearm
    assert not decide_manual_skip_continuation_delivery(
        current.model_copy(update={"status": RunStatus.PAUSED, "pause_reason": "manual_pause"}),
        identity,
    ).rearm
    assert not decide_manual_skip_continuation_delivery(
        current.model_copy(update={"current_step_index": 1}), identity
    ).rearm
    assert not decide_manual_skip_continuation_delivery(
        current.model_copy(update={"accepted_progression_id": "older-batch"}), identity
    ).rearm


def test_executor_exit_owner_preserves_non_active_pause_diagnostics() -> None:
    paused = Run(
        id="run-gate",
        execution_mode="legacy",
        repo_name="project",
        status=RunStatus.PAUSED,
        pause_reason="awaiting_approval",
        routine_source=RoutineSource.LOCAL,
        steps=[],
        created_at=NOW,
        updated_at=NOW,
    )

    decision = decide_legacy_runtime_observation(paused, LegacyRuntimeObservation.EXECUTOR_EXITED)

    assert decision.no_op is True
    assert decision.reason == "awaiting_approval"


@pytest.mark.parametrize(
    ("status", "action", "physical_stop_complete", "accepted", "target"),
    [
        (RunStatus.DRAFT, LegacyRunAction.START, False, True, RunStatus.ACTIVE),
        (RunStatus.ACTIVE, LegacyRunAction.STOP, False, True, RunStatus.STOPPING),
        (RunStatus.ACTIVE, LegacyRunAction.PAUSE, False, False, None),
        (RunStatus.STOPPING, LegacyRunAction.PAUSE, True, True, RunStatus.PAUSED),
        (RunStatus.PAUSED, LegacyRunAction.RESUME, False, True, RunStatus.ACTIVE),
        (RunStatus.ACTIVE, LegacyRunAction.COMPLETE, False, True, RunStatus.COMPLETED),
        (RunStatus.PAUSED, LegacyRunAction.CANCEL, False, False, None),
        (RunStatus.PAUSED, LegacyRunAction.CANCEL, True, True, RunStatus.CANCELLED),
        (RunStatus.COMPLETED, LegacyRunAction.RUNNER_LOST, False, True, None),
        (RunStatus.COMPLETED, LegacyRunAction.RESUME, False, False, None),
    ],
)
def test_run_transition_table(
    status: RunStatus,
    action: LegacyRunAction,
    physical_stop_complete: bool,
    accepted: bool,
    target: RunStatus | None,
) -> None:
    facts = LegacyRunFacts(status=status, executable_runner=True, all_steps_complete=True)
    context = LegacyRunContext(now=NOW, physical_stop_complete=physical_stop_complete)
    before = facts.model_dump()
    first = decide_legacy_run(facts, action, context)
    assert first.accepted is accepted
    assert first.new_status == target
    assert decide_legacy_run(facts, action, context) == first
    assert facts.model_dump() == before


@pytest.mark.parametrize(
    ("status", "action", "cleanup"),
    [
        (RunStatus.COMPLETED, LegacyRunAction.COMPLETE, True),
        (RunStatus.FAILED, LegacyRunAction.FAIL, True),
        (RunStatus.CANCELLED, LegacyRunAction.CANCEL, True),
        (RunStatus.COMPLETED, LegacyRunAction.FAIL, False),
        (RunStatus.FAILED, LegacyRunAction.CANCEL, False),
        (RunStatus.CANCELLED, LegacyRunAction.COMPLETE, False),
    ],
)
def test_terminal_delivery_policy_owns_same_operation_cleanup_and_competing_noop(
    status: RunStatus,
    action: LegacyRunAction,
    cleanup: bool,
) -> None:
    decision = decide_legacy_run(
        LegacyRunFacts(status=status),
        action,
        LegacyRunContext(now=NOW, physical_stop_complete=True),
    )

    assert decision.accepted
    assert decision.no_op
    assert decision.cleanup_terminal_effect is cleanup


def test_available_actions_share_run_policy() -> None:
    assert available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.DRAFT, executable_runner=True)
    ) == ("start",)
    assert available_legacy_run_actions(LegacyRunFacts(status=RunStatus.ACTIVE)) == (
        "pause",
        "cancel",
    )
    assert available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.PAUSED, executable_runner=True)
    ) == (
        "resume",
        "cancel",
    )
    assert available_legacy_run_actions(LegacyRunFacts(status=RunStatus.COMPLETED)) == ()
    stopping = LegacyRunFacts(status=RunStatus.STOPPING)
    assert available_legacy_run_actions(stopping) == ()
    for action in (LegacyRunAction.PAUSE, LegacyRunAction.CANCEL):
        assert not decide_legacy_run_request(stopping, action).accepted
        assert decide_legacy_run(
            stopping,
            action,
            LegacyRunContext(now=NOW, physical_stop_complete=True),
        ).accepted
    manual = ManualGateFacts(
        status=RunStatus.PAUSED,
        pause_reason="manual_gate",
        current_step_index=0,
        steps=(LegacyStepFacts(id="gate", completed=False, manual_gate=True),),
    )
    assert "skip_manual_gate" in available_legacy_run_actions(
        LegacyRunFacts(
            status=RunStatus.PAUSED,
            pause_reason="manual_gate",
            executable_runner=True,
        ),
        manual,
    )
    assert "skip_manual_gate" not in available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.PAUSED, pause_reason="manual_gate"), manual
    )
    assert "skip_manual_gate" not in available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.COMPLETED),
        manual.model_copy(update={"status": RunStatus.COMPLETED}),
    )


def test_resume_request_flow_can_require_operator_runner_selection() -> None:
    facts = LegacyRunFacts(status=RunStatus.PAUSED, executable_runner=False)

    acceptance = decide_legacy_run_request(facts, LegacyRunAction.RESUME)
    availability = decide_legacy_run_request_availability(facts, LegacyRunAction.RESUME)

    assert not acceptance.accepted
    assert availability.available
    assert availability.required_inputs == ("agent_runner",)
    assert "resume" in available_legacy_run_actions(facts)


@pytest.mark.parametrize("action", list(LegacyActivityDeliveryAction))
def test_paused_activity_delivery_is_owner_decided_stale_no_op(
    action: LegacyActivityDeliveryAction,
) -> None:
    decision = decide_legacy_activity_delivery(RunStatus.PAUSED, action)

    assert decision.accepted
    assert not decision.deliver
    assert decision.reason == f"stale {action.value} delivery while paused"


def test_manual_gate_skip_selects_first_unfinished_step_without_mutation() -> None:
    facts = ManualGateFacts(
        status=RunStatus.PAUSED,
        pause_reason="manual_gate",
        current_step_index=0,
        steps=(
            LegacyStepFacts(id="done", completed=True),
            LegacyStepFacts(id="gate", completed=False, manual_gate=True),
        ),
    )
    before = facts.model_dump()
    assert decide_manual_gate_skip(facts, "gate").step_index == 1
    assert not decide_manual_gate_skip(facts, "done").accepted
    assert facts.model_dump() == before


def test_manual_gate_skip_rejects_plain_step_with_spoofed_pause_reason() -> None:
    facts = ManualGateFacts(
        status=RunStatus.PAUSED,
        pause_reason="manual_gate",
        current_step_index=0,
        steps=(LegacyStepFacts(id="plain", completed=False),),
    )
    assert not decide_manual_gate_skip(facts, "plain").accepted
    assert "skip_manual_gate" not in available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.PAUSED, pause_reason="manual_gate"), facts
    )


def test_run_completion_requires_finished_steps_and_start_requires_runner() -> None:
    incomplete = LegacyRunFacts(status=RunStatus.ACTIVE, all_steps_complete=False)
    assert not decide_legacy_run(
        incomplete, LegacyRunAction.COMPLETE, LegacyRunContext(now=NOW)
    ).accepted
    unselected = LegacyRunFacts(status=RunStatus.DRAFT, executable_runner=False)
    assert not decide_legacy_run(
        unselected, LegacyRunAction.START, LegacyRunContext(now=NOW)
    ).accepted
    assert "start" not in available_legacy_run_actions(unselected)


def test_failed_run_reopens_only_with_accepted_failed_task_override() -> None:
    failed = LegacyRunFacts(status=RunStatus.FAILED, executable_runner=True)
    assert not decide_legacy_run(
        failed,
        LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT,
        LegacyRunContext(now=NOW),
    ).accepted
    accepted = decide_legacy_run(
        failed,
        LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT,
        LegacyRunContext(now=NOW, force_accepted_failed_task=True),
    )
    assert accepted.new_status == RunStatus.ACTIVE


@pytest.mark.parametrize(
    ("status", "pause_reason", "expected"),
    [
        (RunStatus.PAUSED, "executor_not_started", LegacyRunAction.RESUME),
        (RunStatus.PAUSED, "manual_pause", None),
        (RunStatus.ACTIVE, "executor_not_started", None),
    ],
)
def test_executor_entry_owner_selects_only_safety_resume(
    status: RunStatus,
    pause_reason: str,
    expected: LegacyRunAction | None,
) -> None:
    run = Run(
        id="run-entry",
        execution_mode="legacy",
        repo_name="project",
        status=status,
        pause_reason=pause_reason,
        routine_source=RoutineSource.LOCAL,
        steps=[],
        created_at=NOW,
        updated_at=NOW,
    )
    decision = decide_legacy_executor_entry(run)
    assert (decision.action if decision is not None else None) == expected


@pytest.mark.parametrize(
    ("status", "observation", "expected", "expected_reason"),
    [
        (
            RunStatus.PAUSED,
            LegacyRecoveryObservation.RETRY_ACCEPTED,
            LegacyRunAction.RESUME,
            "recovery_retry_accepted",
        ),
        (
            RunStatus.PAUSED,
            LegacyRecoveryObservation.SKIP_ACCEPTED,
            LegacyRunAction.RESUME,
            "recovery_skip_accepted",
        ),
        (RunStatus.ACTIVE, LegacyRecoveryObservation.SKIP_ACCEPTED, None, None),
        (
            RunStatus.PAUSED,
            LegacyRecoveryObservation.ABANDON_ACCEPTED,
            LegacyRunAction.FAIL,
            "recovery_abandoned",
        ),
        (
            RunStatus.ACTIVE,
            LegacyRecoveryObservation.ABANDON_ACCEPTED,
            LegacyRunAction.FAIL,
            "recovery_abandoned",
        ),
    ],
)
def test_recovery_consequence_table_is_action_specific(
    status: RunStatus,
    observation: LegacyRecoveryObservation,
    expected: LegacyRunAction | None,
    expected_reason: str | None,
) -> None:
    decision = decide_legacy_recovery_consequence(status, observation)
    assert (decision.action if decision is not None else None) == expected
    assert (decision.reason if decision is not None else None) == expected_reason
