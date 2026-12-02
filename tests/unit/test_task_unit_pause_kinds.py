"""Task-unit pauses carry the pause kind that says who must act."""

from orchestrator.config import pause_kind_for_reason
from orchestrator.graph import TASK_REVISION_EXHAUSTED, TASK_UNIT_UNDECIDED


def test_an_exhausted_unit_waits_for_operator_input() -> None:
    assert pause_kind_for_reason(TASK_REVISION_EXHAUSTED) == "awaiting_input"


def test_an_undecided_unit_is_a_system_fault() -> None:
    # Invariant I3 broken: a kernel defect, not a decision for the operator.
    assert pause_kind_for_reason(TASK_UNIT_UNDECIDED) == "system_fault"
