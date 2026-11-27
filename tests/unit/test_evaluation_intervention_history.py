"""Known lifecycle history, rather than current active state, proves no intervention."""

from datetime import UTC, datetime

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    LifecycleProjection,
    initial_projection,
    reduce_event,
    projection_from_checkpoint,
    projection_to_checkpoint,
    lifecycle_intervention_history_view,
)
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


def _retry(position: int, kind: ActorKind) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"retry-{position}",
        run_id="history-run",
        position=position,
        event_type="outbox_requeued",
        schema_version=1,
        actor=Actor(kind=kind),
        timestamp=datetime(2026, 11, 13, tzinfo=UTC),
        causation_id="delivery",
        payload={
            "run_id": "history-run",
            "outbox_id": position,
            "event_id": "delivery",
            "kind": "snapshot_cleanup",
            "previous_status": "failed",
            "previous_attempts": 3,
            "previous_last_error": "refused",
            "operator": "startup-cleanup-recovery",
            "graph_position": position,
        },
    )


def test_cleanup_retry_passes_qualification_but_human_retry_does_not() -> None:
    state = reduce_event(initial_projection(), _event(1, "accept_run", "draft", "queued"))
    state = reduce_event(state, _event(2, "start", "queued", "active"))
    automatic = reduce_event(state, _retry(3, ActorKind.SYSTEM))
    verdict = _verdict()
    assert enforce_current_evaluation_protocol(verdict, automatic) is verdict
    human = _retry(4, ActorKind.HUMAN)
    direct = reduce_event(automatic, human)
    replayed = reduce_event(projection_from_checkpoint(projection_to_checkpoint(automatic)), human)
    assert lifecycle_intervention_history_view(direct) == lifecycle_intervention_history_view(
        replayed
    )
    history = lifecycle_intervention_history_view(direct)
    assert history is not None and history.manual_outbox_requeues == 1
    result = enforce_current_evaluation_protocol(verdict, replayed)
    assert not result.passed
    assert any("manual outbox" in reason for reason in result.violations)
