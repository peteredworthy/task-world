"""Tests for token/cost fallback from per-entry metrics when action log aggregates are zero.

Covers the scenario where the CLI agent result event reports zero usage (overwriting
the per-turn accumulated total), leaving aggregate totals at zero while per-entry
metrics still hold valid turn-level data.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from orchestrator.runners import extract_metrics_and_usage
from orchestrator.state.models import (
    ActionEntryKind,
    ActionLog,
    ActionLogEntry,
    TurnMetrics,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_entry(
    gen_ai_usage_input_tokens: int,
    gen_ai_usage_output_tokens: int,
    cache_read: int = 0,
    cache_creation: int = 0,
    kind: ActionEntryKind = ActionEntryKind.ASSISTANT_TEXT,
) -> ActionLogEntry:
    return ActionLogEntry(
        kind=kind,
        metrics=TurnMetrics(
            gen_ai_usage_input_tokens=gen_ai_usage_input_tokens,
            gen_ai_usage_output_tokens=gen_ai_usage_output_tokens,
            gen_ai_usage_cache_read_input_tokens=cache_read,
            gen_ai_usage_cache_creation_input_tokens=cache_creation,
        ),
    )


def _make_tool_entry() -> ActionLogEntry:
    return ActionLogEntry(kind=ActionEntryKind.TOOL_USE)  # no metrics


def _make_action_log(
    entries: list[ActionLogEntry],
    *,
    total_input: int = 0,
    total_output: int = 0,
    total_cache_read: int = 0,
    total_cache_creation: int = 0,
    agent_model: str | None = "claude-sonnet-4-6",
) -> ActionLog:
    return ActionLog(
        entries=entries,
        agent_model=agent_model,
        gen_ai_usage_input_tokens=total_input,
        gen_ai_usage_output_tokens=total_output,
        gen_ai_usage_cache_read_input_tokens=total_cache_read,
        gen_ai_usage_cache_creation_input_tokens=total_cache_creation,
    )


def _make_result(action_log: ActionLog | None) -> Any:
    from orchestrator.runners.types import ExecutionMetrics

    return SimpleNamespace(
        action_log=action_log,
        metrics=ExecutionMetrics(),
    )


# ---------------------------------------------------------------------------
# extract_metrics_and_usage
# ---------------------------------------------------------------------------


class TestExtractMetricsAndUsage:
    def test_uses_aggregate_when_populated(self) -> None:
        """When aggregate totals are non-zero, they take precedence over per-entry."""
        al = _make_action_log(
            entries=[_make_entry(gen_ai_usage_input_tokens=999, gen_ai_usage_output_tokens=888)],
            total_input=1000,
            total_output=500,
        )
        result = _make_result(al)
        metrics, usage = extract_metrics_and_usage(result)

        assert len(usage) == 1
        assert usage[0].gen_ai_usage_input_tokens == 1000
        assert usage[0].gen_ai_usage_output_tokens == 500
        assert metrics.gen_ai_usage_input_tokens == 1000
        assert metrics.gen_ai_usage_output_tokens == 500

    def test_falls_back_to_per_entry_when_aggregate_is_zero(self) -> None:
        """When aggregates are zero but entries have metrics, sum entries instead."""
        al = _make_action_log(
            entries=[
                _make_entry(
                    gen_ai_usage_input_tokens=500, gen_ai_usage_output_tokens=200, cache_read=100
                ),
                _make_tool_entry(),  # no metrics — should be skipped
                _make_entry(
                    gen_ai_usage_input_tokens=300, gen_ai_usage_output_tokens=150, cache_creation=50
                ),
            ],
            total_input=0,
            total_output=0,
        )
        result = _make_result(al)
        metrics, usage = extract_metrics_and_usage(result)

        assert len(usage) == 1
        assert usage[0].gen_ai_usage_input_tokens == 800
        assert usage[0].gen_ai_usage_output_tokens == 350
        assert usage[0].gen_ai_usage_cache_read_input_tokens == 100
        assert usage[0].gen_ai_usage_cache_creation_input_tokens == 50
        assert metrics.gen_ai_usage_input_tokens == 800
        assert metrics.gen_ai_usage_output_tokens == 350
        assert metrics.gen_ai_usage_cache_read_input_tokens == 150  # cache_read + cache_creation

    def test_returns_empty_when_no_action_log(self) -> None:
        result = _make_result(action_log=None)
        result.metrics.gen_ai_usage_input_tokens = 12
        result.metrics.gen_ai_usage_output_tokens = 4
        result.metrics.duration_ms = 99
        result.model = "known-model"
        metrics, usage = extract_metrics_and_usage(result)

        assert len(usage) == 1
        assert usage[0].model == "known-model"
        assert usage[0].gen_ai_usage_input_tokens == 12
        assert usage[0].latency_ms == 99
        assert usage[0].rate_missing is True

    def test_returns_empty_when_aggregate_zero_and_no_entry_metrics(self) -> None:
        """No usage extracted when aggregate is 0 and entries have no metrics either."""
        al = _make_action_log(
            entries=[_make_tool_entry(), _make_tool_entry()],
            total_input=0,
            total_output=0,
        )
        result = _make_result(al)
        metrics, usage = extract_metrics_and_usage(result)

        assert usage == []
        assert metrics.gen_ai_usage_input_tokens == 0

    def test_uses_measured_result_duration_not_action_log_total(self) -> None:
        al = _make_action_log(entries=[_make_entry(10, 2)], total_input=10, total_output=2)
        al.total_duration_ms = 9_999
        result = _make_result(al)
        result.metrics.duration_ms = 123

        metrics, usage = extract_metrics_and_usage(result)

        assert usage[0].latency_ms == 123
        assert metrics.duration_ms == 123

    def test_real_world_1_9m_tokens_scenario(self) -> None:
        """Simulate the 1.9M-displayed-tokens scenario: aggregate=0, entries have data."""
        turns = [
            _make_entry(gen_ai_usage_input_tokens=100_000, gen_ai_usage_output_tokens=5_000),
            _make_entry(gen_ai_usage_input_tokens=200_000, gen_ai_usage_output_tokens=8_000),
            _make_entry(
                gen_ai_usage_input_tokens=1_600_000,
                gen_ai_usage_output_tokens=30_000,
                cache_read=500_000,
            ),
        ]
        al = _make_action_log(entries=turns, total_input=0, total_output=0)
        result = _make_result(al)
        metrics, usage = extract_metrics_and_usage(result)

        assert len(usage) == 1
        assert usage[0].gen_ai_usage_input_tokens == 1_900_000
        assert usage[0].gen_ai_usage_output_tokens == 43_000
        assert usage[0].gen_ai_usage_cache_read_input_tokens == 500_000
        assert metrics.gen_ai_usage_input_tokens == 1_900_000
        assert metrics.gen_ai_usage_output_tokens == 43_000


def test_run_presenter_preserves_recorded_aggregates_without_legacy_attempt_hydration() -> None:
    from orchestrator.api import compute_run_metrics
    from orchestrator.state import Run

    run = Run(
        repo_name="repo",
        total_duration_ms=741,
        total_num_actions=7,
        total_tokens_read=100,
        total_tokens_write=50,
        total_tokens_cache=10,
    )
    metrics = compute_run_metrics(run)
    assert metrics.total_duration_ms == 741
    assert metrics.total_num_actions == 7
    assert metrics.total_tokens_read == 100
    assert metrics.total_tokens_write == 50
    assert metrics.total_tokens_cache == 10
    assert metrics.estimated_cost_usd is None
    assert metrics.cost_disclaimer == "Cost unavailable: no per-model usage was recorded."


def test_run_presenter_does_not_guess_prices_for_missing_rates() -> None:
    from orchestrator.api import compute_run_metrics
    from orchestrator.state import ModelTokenUsage, Run

    run = Run(
        repo_name="repo",
        token_usage_by_model=[
            ModelTokenUsage(model="unknown", gen_ai_usage_input_tokens=100, rate_missing=True)
        ],
    )
    metrics = compute_run_metrics(run)
    assert metrics.total_tokens_read == 100
    assert metrics.estimated_cost_usd is None
    assert (
        metrics.cost_disclaimer
        == "Cost unavailable: pricing is missing for one or more recorded models."
    )


def test_recorded_zero_cost_is_preserved() -> None:
    from orchestrator.api import compute_run_metrics
    from orchestrator.state import ModelTokenUsage, Run

    metrics = compute_run_metrics(
        Run(
            repo_name="repo",
            token_usage_by_model=[
                ModelTokenUsage(
                    model="free", gen_ai_usage_input_tokens=100, cost_usd=0, rate_missing=False
                )
            ],
        )
    )
    assert metrics.estimated_cost_usd == 0
