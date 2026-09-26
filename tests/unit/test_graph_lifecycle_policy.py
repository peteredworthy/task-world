"""Kernel lifecycle decisions and their operator action readback."""

from orchestrator.graph import decide_graph_lifecycle
from orchestrator.graph_runtime import graph_public_actions


def test_graph_lifecycle_policy_edges_and_prerequisites() -> None:
    cases = [
        ("draft", "accept_run", None, "queued"),
        ("queued", "start", None, "active"),
        ("active", "pause", None, "pausing"),
        ("pausing", "pause", None, "paused"),
        ("paused", "resume", None, "resuming"),
        ("resuming", "resume", None, "active"),
        ("failed", "resume", "operator", "resuming"),
        ("active", "cancel", None, "cancelling"),
        ("paused", "cancel", None, "cancelling"),
        ("cancelling", "cancel", None, "cancelled"),
        ("active", "complete", None, "completed"),
        ("queued", "fail", None, "failed"),
    ]
    for state, action, actor_role, target in cases:
        decision = decide_graph_lifecycle(state, action, actor_role=actor_role)
        assert decision.target_state == target
        assert decision.rejection_reason is None
        assert decide_graph_lifecycle(state, action, actor_role=actor_role) == decision

    assert decide_graph_lifecycle("failed", "resume").rejection_reason is not None
    assert decide_graph_lifecycle("completed", "fail").rejection_reason == (
        "terminal run: completed"
    )
    assert decide_graph_lifecycle("queued", "complete").rejection_reason == (
        "illegal transition from queued"
    )
    assert (
        decide_graph_lifecycle("active", "complete", required_effects_pending=True).rejection_reason
        == "required graph effects remain pending"
    )
    assert (
        decide_graph_lifecycle("active", "complete", execution_attempts_open=True).rejection_reason
        == "runner execution attempts remain open"
    )
    blockers = ({"kind": "task_not_accepted", "reason": "task pending"},)
    blocked = decide_graph_lifecycle("active", "complete", final_blockers=blockers)
    assert blocked.rejection_reason == "final invariant blockers remain"
    assert blocked.blockers == blockers


def test_recovery_no_successor_failure_requires_current_active_graph_state() -> None:
    assert decide_graph_lifecycle("active", "recovery_no_successor").target_state == "failed"
    for stale_state in ("paused", "cancelling", "cancelled", "completed", "failed"):
        decision = decide_graph_lifecycle(stale_state, "recovery_no_successor")
        assert decision.target_state is None
        assert decision.rejection_reason is not None


def test_graph_operator_actions_respect_kernel_edges_and_composite_state() -> None:
    cases = [
        ("queued", "draft", False, False, False, ("start",)),
        ("active", "active", False, False, False, ("pause", "cancel")),
        ("pausing", "stopping", False, False, False, ()),
        ("paused", "paused", False, False, False, ("resume", "cancel")),
        ("resuming", "active", False, False, False, ()),
        ("cancelling", "stopping", False, False, False, ()),
        ("failed", "failed", False, False, False, ("resume",)),
        ("completed", "finalizing", False, False, False, ("resume",)),
        ("completed", "completed", False, False, False, ()),
        ("active", "stopping", True, True, False, ("cancel",)),
        ("active", "stopping", True, False, False, ()),
        ("paused", "paused", False, False, True, ("cancel",)),
        ("failed", "failed", False, False, True, ()),
        ("failed", "blocked", False, False, False, ("resume",)),
    ]
    for state, status, pending_stop, pending_pause, pending_activation, expected in cases:
        assert (
            graph_public_actions(
                state,
                status,
                pending_stop=pending_stop,
                pending_pause=pending_pause,
                pending_activation=pending_activation,
                missing_history_after_legacy_activity=False,
            )
            == expected
        )

    assert (
        graph_public_actions(
            None,
            "blocked",
            pending_stop=False,
            pending_pause=False,
            pending_activation=False,
            missing_history_after_legacy_activity=True,
        )
        == ()
    )
