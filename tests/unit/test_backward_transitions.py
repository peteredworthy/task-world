"""Tests for the persisted transition tracker model."""

from orchestrator.state import TransitionTracker


def test_transition_tracker_init() -> None:
    """TransitionTracker initializes with empty counts."""
    tracker = TransitionTracker()
    assert tracker.counts == {}


def test_transition_tracker_record() -> None:
    """record_transition increments the count."""
    tracker = TransitionTracker()
    tracker.record_transition("S-01", "S-02")
    assert tracker.get_count("S-01", "S-02") == 1
    tracker.record_transition("S-01", "S-02")
    assert tracker.get_count("S-01", "S-02") == 2


def test_transition_tracker_can_transition_allows() -> None:
    """can_transition returns True when under max iterations."""
    tracker = TransitionTracker()
    tracker.record_transition("S-01", "S-02")
    assert tracker.can_transition("S-01", "S-02", max_iterations=3) is True


def test_transition_tracker_can_transition_blocks_at_max() -> None:
    """can_transition returns False when at max iterations."""
    tracker = TransitionTracker()
    tracker.record_transition("S-01", "S-02")
    tracker.record_transition("S-01", "S-02")
    tracker.record_transition("S-01", "S-02")
    assert tracker.can_transition("S-01", "S-02", max_iterations=3) is False


def test_transition_tracker_get_count_nonexistent() -> None:
    """get_count returns 0 for non-existent transitions."""
    tracker = TransitionTracker()
    assert tracker.get_count("S-01", "S-02") == 0


def test_transition_tracker_independent_transitions() -> None:
    """Different transitions are tracked independently."""
    tracker = TransitionTracker()
    tracker.record_transition("S-01", "S-02")
    tracker.record_transition("S-02", "S-03")
    assert tracker.get_count("S-01", "S-02") == 1
    assert tracker.get_count("S-02", "S-03") == 1
    assert tracker.get_count("S-01", "S-03") == 0
