"""Run response presenters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from orchestrator.api.schemas.tasks import (
    ModelTokenUsageSchema,
)
from orchestrator.state import Run
from orchestrator.state.models import ModelTokenUsage


@dataclass(frozen=True)
class RunMetricSummary:
    total_tokens_read: int
    total_tokens_write: int
    total_tokens_cache: int
    total_duration_ms: int
    total_num_actions: int
    token_usage_by_model: list[ModelTokenUsage]
    estimated_cost_usd: float | None
    cost_disclaimer: str | None


def compute_run_metrics(run: Run) -> RunMetricSummary:
    """Present maintained run aggregates; missing usage never erases other facts."""
    usage = run.token_usage_by_model
    tokens_read = run.total_tokens_read
    tokens_write = run.total_tokens_write
    tokens_cache = run.total_tokens_cache
    estimated_cost_usd = None
    if usage:
        tokens_read = sum(item.gen_ai_usage_input_tokens for item in usage)
        tokens_write = sum(item.gen_ai_usage_output_tokens for item in usage)
        tokens_cache = sum(
            item.gen_ai_usage_cache_read_input_tokens
            + item.gen_ai_usage_cache_creation_input_tokens
            for item in usage
        )
        if any(item.rate_missing for item in usage):
            cost_disclaimer = (
                "Cost unavailable: pricing is missing for one or more recorded models."
            )
        else:
            estimated_cost_usd = round(sum(item.cost_usd for item in usage), 6)
            cost_disclaimer = "Per-model cost captured at execution time."
    else:
        cost_disclaimer = "Cost unavailable: no per-model usage was recorded."
    return RunMetricSummary(
        total_tokens_read=tokens_read,
        total_tokens_write=tokens_write,
        total_tokens_cache=tokens_cache,
        total_duration_ms=run.total_duration_ms,
        total_num_actions=run.total_num_actions,
        token_usage_by_model=usage,
        estimated_cost_usd=estimated_cost_usd,
        cost_disclaimer=cost_disclaimer,
    )


def token_usage_to_schema(usage: Any) -> ModelTokenUsageSchema:
    return ModelTokenUsageSchema(
        model=usage.model,
        gen_ai_usage_cache_read_input_tokens=usage.gen_ai_usage_cache_read_input_tokens,
        gen_ai_usage_cache_creation_input_tokens=usage.gen_ai_usage_cache_creation_input_tokens,
        gen_ai_usage_input_tokens=usage.gen_ai_usage_input_tokens,
        gen_ai_usage_output_tokens=usage.gen_ai_usage_output_tokens,
        gen_ai_usage_reasoning_output_tokens=usage.gen_ai_usage_reasoning_output_tokens,
        gen_ai_response_finish_reasons=list(usage.gen_ai_response_finish_reasons),
        cost_usd=round(usage.cost_usd, 6),
        latency_ms=usage.latency_ms,
        rate_missing=usage.rate_missing,
    )


__all__ = [
    "compute_run_metrics",
    "token_usage_to_schema",
]
