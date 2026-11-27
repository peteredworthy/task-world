"""Known lifecycle history, rather than current active state, proves no intervention."""

import pytest

from orchestrator.graph import LifecycleProjection, initial_projection, reduce_event
from orchestrator.graph_runtime import EvaluationOracleVerdict, enforce_current_evaluation_protocol
from tests.unit.test_verification_lifecycle_history import _event


pytestmark = pytest.mark.graph_qualification


def _verdict() -> EvaluationOracleVerdict:
    return EvaluationOracleVerdict(
        case_id="single-batch",
        passed=True,
        oracle_sha256="frozen",
        accepted_tree_sha="a" * 40,
        violations=(),
        causal_record_ids=(),
    )


def test_initial_start_authorization_does_not_count_as_intervention() -> None:
    state = reduce_event(initial_projection(), _event(1, "accept_run", "draft", "queued"))
    state = reduce_event(state, _event(2, "start", "queued", "active"))
    verdict = _verdict()
    assert enforce_current_evaluation_protocol(verdict, state) is verdict


def test_resumed_active_run_cannot_pass_no_intervention_qualification() -> None:
    state = reduce_event(initial_projection(), _event(1, "resume", "paused", "active"))
    result = enforce_current_evaluation_protocol(_verdict(), state)
    assert not result.passed
    assert any("lifecycle" in reason for reason in result.violations)


def test_unknown_old_lifecycle_history_cannot_be_interpreted_as_zero() -> None:
    state = initial_projection().model_copy(
        update={"lifecycle": LifecycleProjection(run_state="active")}
    )
    result = enforce_current_evaluation_protocol(_verdict(), state)
    assert not result.passed
    assert any("unavailable" in reason for reason in result.violations)
