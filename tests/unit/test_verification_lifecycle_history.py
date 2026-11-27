"""Canonical intervention history cannot disappear when a run becomes active again."""

from datetime import UTC, datetime
from typing import Any

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    LifecycleProjection,
    initial_projection,
    lifecycle_intervention_history_view,
    projection_to_checkpoint,
    projection_from_checkpoint,
    reduce_event,
)


pytestmark = pytest.mark.graph_qualification


def _event(position: int, command: str, before: str, after: str, **extra: Any) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"lifecycle-{position}",
        run_id="history-run",
        position=position,
        event_type="run_lifecycle_changed",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 11, 13, tzinfo=UTC),
        payload={
            "command_type": command,
            "from_state": before,
            "to_state": after,
            "trigger": command,
            **extra,
        },
    )


def _started():
    state = reduce_event(initial_projection(), _event(1, "accept_run", "draft", "queued"))
    return reduce_event(state, _event(2, "start", "queued", "active"))


def test_resuming_to_active_preserves_observed_intervention_history() -> None:
    before = _started()
    paused = reduce_event(before, _event(3, "pause", "active", "paused", pause_kind="operator"))
    resumed = reduce_event(paused, _event(4, "resume", "paused", "active"))
    history = projection_to_checkpoint(resumed)["state"]["lifecycle"].get("intervention_history")
    assert history is not None, "accepted resume history must survive returning to active"
    assert history["resume_transitions"] == 1
    assert history["operator_pause_transitions"] == 1
    assert history["last_observed_position"] == 4
    assert resumed.nodes is before.nodes
    assert (
        projection_to_checkpoint(before)["state"]["lifecycle"]["intervention_history"][
            "resume_transitions"
        ]
        == 0
    )


def test_old_projection_without_history_remains_explicitly_unavailable() -> None:
    state = initial_projection().model_copy(
        update={"lifecycle": LifecycleProjection(run_state="active")}
    )
    resumed = reduce_event(state, _event(10, "resume", "paused", "active"))
    assert (
        projection_to_checkpoint(resumed)["state"]["lifecycle"].get("intervention_history") is None
    )


def test_manual_outbox_requeue_is_retained_across_checkpoint_replay() -> None:
    state = _started()
    requeued = EventEnvelope(
        event_id="manual-requeue",
        run_id="history-run",
        position=3,
        event_type="outbox_requeued",
        schema_version=1,
        actor=Actor(kind=ActorKind.HUMAN, id="operator"),
        timestamp=datetime(2026, 11, 13, tzinfo=UTC),
        payload={
            "run_id": "history-run",
            "outbox_id": 1,
            "event_id": "delivery",
            "kind": "agent_dispatch",
            "previous_status": "failed",
            "previous_attempts": 3,
            "previous_last_error": "refused",
            "operator": "operator",
            "graph_position": 2,
        },
    )
    after = reduce_event(state, requeued)
    history = lifecycle_intervention_history_view(after)
    assert history is not None
    assert history.manual_outbox_requeues == 1
    assert history.resume_transitions == 0
    assert (
        lifecycle_intervention_history_view(
            projection_from_checkpoint(projection_to_checkpoint(after))
        )
        == history
    )
    before_history = lifecycle_intervention_history_view(state)
    assert before_history is not None
    assert before_history.manual_outbox_requeues == 0


@pytest.mark.parametrize(
    "kind", [ActorKind.SYSTEM, ActorKind.CONTROLLER, ActorKind.SCHEDULER, ActorKind.AGENT]
)
def test_automatic_requeue_is_retained_but_not_a_manual_intervention(kind: ActorKind) -> None:
    event = EventEnvelope(
        event_id="automatic-requeue",
        run_id="history-run",
        position=3,
        event_type="outbox_requeued",
        schema_version=1,
        actor=Actor(kind=kind),
        causation_id="delivery",
        timestamp=datetime(2026, 11, 13, tzinfo=UTC),
        payload={
            "run_id": "history-run",
            "outbox_id": 1,
            "event_id": "delivery",
            "kind": "snapshot_cleanup",
            "previous_status": "failed",
            "previous_attempts": 3,
            "previous_last_error": "refused",
            "operator": "operator",
            "graph_position": 3,
        },
    )
    after = reduce_event(_started(), event)
    history = lifecycle_intervention_history_view(after)
    assert history is not None
    assert history.manual_outbox_requeues == 0
    assert history.last_observed_position == 3
    assert (
        lifecycle_intervention_history_view(
            projection_from_checkpoint(projection_to_checkpoint(after))
        )
        == history
    )
