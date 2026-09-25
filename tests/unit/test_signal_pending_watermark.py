"""The signal consumer's pending scan starts at a watermark instead of all history."""

from orchestrator.workflow import pending_signal_runs


def test_no_signals_keeps_watermark_at_zero() -> None:
    assert pending_signal_runs([], set()) == ([], 0)


def test_all_processed_moves_watermark_past_newest_signal() -> None:
    rows = [("run-a", 3), ("run-b", 7)]
    assert pending_signal_runs(rows, {3, 7}) == ([], 8)


def test_watermark_stays_at_lowest_unprocessed_signal() -> None:
    rows = [("run-a", 3), ("run-b", 5), ("run-a", 7), ("run-c", 9)]

    pending, watermark = pending_signal_runs(rows, {3, 9})

    assert pending == ["run-b", "run-a"]
    assert watermark == 5


def test_each_run_is_reported_once_in_position_order() -> None:
    rows = [("run-a", 2), ("run-a", 4), ("run-b", 6)]
    assert pending_signal_runs(rows, set()) == (["run-a", "run-b"], 2)
