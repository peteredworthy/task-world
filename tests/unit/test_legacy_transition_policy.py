"""Pure legacy run and manual-gate decisions."""

from datetime import datetime, timezone

import pytest

from orchestrator.config import RunStatus
from orchestrator.workflow.legacy_policy import (
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    LegacyStepFacts,
    ManualGateFacts,
    available_legacy_run_actions,
    decide_legacy_run,
    decide_legacy_run_request,
    decide_manual_gate_skip,
)


NOW = datetime(2026, 9, 25, tzinfo=timezone.utc)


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
        LegacyRunFacts(status=RunStatus.PAUSED, pause_reason="manual_gate"), manual
    )
    assert "skip_manual_gate" not in available_legacy_run_actions(
        LegacyRunFacts(status=RunStatus.COMPLETED),
        manual.model_copy(update={"status": RunStatus.COMPLETED}),
    )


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
