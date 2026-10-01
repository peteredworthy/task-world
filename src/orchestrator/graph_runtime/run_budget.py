"""Typed readback and optional evaluation limits for graph-run effort.

Ordinary runs omit ``GraphExecutionBudget`` and keep existing behavior. The
explicit evaluation budget is bounded to the five-case card's reviewed
ceilings; its durable start count is sourced from canonical baseline events.
"""

from __future__ import annotations

from typing import Literal

from orchestrator.config import RunnerStartLimit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr


class GraphExecutionBudget(BaseModel):
    """Opt-in runner-start ceiling for a bounded graph evaluation run.

    Values may lower the evaluation-card ceiling, but cannot raise it. Ordinary
    runs omit this object and retain their existing behavior.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_runner_starts: RunnerStartLimit


class RepeatedRunFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: StrictStr
    command_sha256: StrictStr
    failed_test_ids: tuple[StrictStr, ...]
    count: StrictInt = Field(ge=2)
    disposition: Literal["repeated_failure_observed_no_run_policy"]


class RunEffortAccounting(BaseModel):
    """Durable counters across runner sessions, repairs, recovery and questions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: StrictStr
    runner_execution_count: StrictInt = Field(ge=0)
    recovery_request_count: StrictInt = Field(ge=0)
    decision_rejection_count: StrictInt = Field(ge=0)
    semantic_correction_rejection_count: StrictInt = Field(ge=0)
    environment_blockage_rejection_count: StrictInt = Field(ge=0)
    format_rejection_count: StrictInt = Field(ge=0)
    rejection_category_unknown_count: StrictInt = Field(ge=0)
    clarification_request_count: StrictInt = Field(ge=0)
    usage_read_model_available: StrictBool
    usage_event_count: StrictInt = Field(ge=0)
    usage_execution_count: StrictInt = Field(ge=0)
    runner_executions_without_usage_fact: StrictInt = Field(ge=0)
    total_reported_tokens: StrictInt = Field(ge=0)
    priced_usage_event_count: StrictInt = Field(ge=0)
    unpriced_usage_event_count: StrictInt = Field(ge=0)
    reported_cost_usd: StrictFloat = Field(ge=0)
    repeated_failures: tuple[RepeatedRunFailure, ...] = ()
    run_allowance_configured: StrictBool = False
    remaining_run_allowance: StrictInt | None = None
    runner_start_limit: StrictInt | None = Field(default=None, ge=1, le=16)
