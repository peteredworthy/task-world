"""Pure approval eligibility for a legacy human step gate."""

from datetime import datetime, timezone

import pytest

from orchestrator.config import RunStatus
from orchestrator.workflow import StepApprovalFacts, decide_step_human_approval


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("mode", "status", "current", "step", "completed", "has_gate", "accepted"),
    [
        ("legacy", RunStatus.DRAFT, 0, 0, False, True, True),
        ("legacy", RunStatus.ACTIVE, 0, 0, False, True, True),
        ("legacy", RunStatus.PAUSED, 0, 0, False, True, True),
        ("graph", RunStatus.ACTIVE, 0, 0, False, True, False),
        ("legacy", RunStatus.CANCELLED, 0, 0, False, True, False),
        ("legacy", RunStatus.COMPLETED, 0, 0, False, True, False),
        ("legacy", RunStatus.ACTIVE, 0, 1, False, True, False),
        ("legacy", RunStatus.ACTIVE, 0, 0, True, True, False),
        ("legacy", RunStatus.ACTIVE, 0, 0, False, False, False),
    ],
)
def test_step_approval_policy_prerequisites(
    mode: str,
    status: RunStatus,
    current: int,
    step: int,
    completed: bool,
    has_gate: bool,
    accepted: bool,
) -> None:
    facts = StepApprovalFacts(
        execution_mode=mode,
        run_status=status,
        current_step_index=current,
        step_id="step-1",
        step_index=step,
        step_completed=completed,
        has_human_gate=has_gate,
    )
    original = facts.model_copy(deep=True)

    first = decide_step_human_approval(facts, approved_by="reviewer", approved_at=NOW)
    second = decide_step_human_approval(facts, approved_by="reviewer", approved_at=NOW)

    assert first == second
    assert first.accepted is accepted
    assert facts == original


def test_step_approval_policy_requires_identity_and_timezone() -> None:
    facts = StepApprovalFacts(
        execution_mode="legacy",
        run_status=RunStatus.ACTIVE,
        current_step_index=0,
        step_id="step-1",
        step_index=0,
        step_completed=False,
        has_human_gate=True,
    )
    assert not decide_step_human_approval(facts, approved_by=" ", approved_at=NOW).accepted
    assert not decide_step_human_approval(
        facts, approved_by="reviewer", approved_at=NOW.replace(tzinfo=None)
    ).accepted
