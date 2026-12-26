"""Typed readback and optional evaluation limits for graph-run effort.

Ordinary runs omit ``GraphExecutionBudget`` and keep existing behavior. The
explicit evaluation budget is bounded to the five-case card's reviewed
ceilings; its durable start count is sourced from canonical baseline events.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from orchestrator.config import GraphExecutionBudget

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model, RunModel
from orchestrator.graph_runtime.evaluation_authority import (
    EvaluationAdmissionError,
    validate_bound_evaluation_run,
)
from orchestrator.graph_runtime.errors import GraphExecutionBudgetExhaustedError


GRAPH_BUDGET_EXHAUSTED = "graph_execution_budget_exhausted"


class ExecutionBudgetState(BaseModel):
    """Canonical effort facts sampled by the caller's current transaction."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    policy: GraphExecutionBudget
    runner_starts: int = 0
    rejected_answers: int = 0
    execution_starts: int = 0
    execution_rejected_answers: int = 0
    node_runner_starts: int = 0
    first_start_at: datetime | None = None
    execution_started_at: datetime | None = None
    exhausted_reason: str | None = None
    batch_deadline_at: datetime | None = None
    batch_runner_starts: int = 0
    batch_rejected_answers: int = 0

    @property
    def ordinary_start_ceiling(self) -> bool:
        """Only starts-only policies permit deterministic work past this limit."""
        return (
            self.batch_deadline_at is None
            and self.runner_starts >= self.policy.max_runner_starts
            and set(self.policy.model_dump(exclude_none=True)) == {"max_runner_starts"}
        )

    def deadline_at(self) -> datetime | None:
        deadlines: list[datetime] = []
        if self.batch_deadline_at is not None:
            deadlines.append(self.batch_deadline_at)
        if self.first_start_at is not None and self.policy.max_run_wall_seconds is not None:
            deadlines.append(
                self.first_start_at + timedelta(seconds=self.policy.max_run_wall_seconds)
            )
        if (
            self.execution_started_at is not None
            and self.policy.max_execution_wall_seconds is not None
        ):
            deadlines.append(
                self.execution_started_at
                + timedelta(seconds=self.policy.max_execution_wall_seconds)
            )
        return min(deadlines) if deadlines else None

    def block_reason(self, *, now: datetime, starting: bool = False) -> str | None:
        """Admission is a pure predicate; equality spends a finite allowance."""
        if self.exhausted_reason is not None:
            return self.exhausted_reason
        deadline = self.deadline_at()
        if deadline is not None and now >= deadline:
            return f"{GRAPH_BUDGET_EXHAUSTED}: deadline {deadline.isoformat()}"
        if self.batch_rejected_answers >= 160:
            return f"{GRAPH_BUDGET_EXHAUSTED}: batch rejected answers {self.batch_rejected_answers}/160"
        if (
            self.policy.max_rejected_answers is not None
            and self.rejected_answers >= self.policy.max_rejected_answers
        ):
            return f"{GRAPH_BUDGET_EXHAUSTED}: rejected answers {self.rejected_answers}/{self.policy.max_rejected_answers}"
        if (
            self.policy.max_execution_rejected_answers is not None
            and self.execution_rejected_answers >= self.policy.max_execution_rejected_answers
        ):
            return f"{GRAPH_BUDGET_EXHAUSTED}: execution rejected answers {self.execution_rejected_answers}/{self.policy.max_execution_rejected_answers}"
        if starting and self.execution_starts == 0:
            if self.batch_runner_starts >= 80:
                return (
                    f"{GRAPH_BUDGET_EXHAUSTED}: batch runner starts {self.batch_runner_starts}/80"
                )
            if self.runner_starts >= self.policy.max_runner_starts:
                return f"{GRAPH_BUDGET_EXHAUSTED}: runner starts {self.runner_starts}/{self.policy.max_runner_starts}"
            if (
                self.policy.max_executions_per_node is not None
                and self.node_runner_starts >= self.policy.max_executions_per_node
            ):
                return f"{GRAPH_BUDGET_EXHAUSTED}: node runner starts {self.node_runner_starts}/{self.policy.max_executions_per_node}"
        return None


async def read_execution_budget_state(
    session: AsyncSession,
    run_id: str,
    *,
    execution_id: str | None = None,
    node_id: str | None = None,
    now: datetime,
) -> ExecutionBudgetState | None:
    """Read bounded SQL aggregates, never rehydrate a run's graph event history."""
    run = await session.get(RunModel, run_id)
    if run is None:
        return None
    try:
        admission = await validate_bound_evaluation_run(session, run_id=run_id, now=now)
    except EvaluationAdmissionError as exc:
        raise GraphExecutionBudgetExhaustedError(
            f"{GRAPH_BUDGET_EXHAUSTED}: {exc.cause}: {exc}"
        ) from exc
    if "graph_execution_budget" not in run.config:
        return None
    policy = GraphExecutionBudget.model_validate(run.config["graph_execution_budget"])
    graph_rows = EventV2Model.aggregate_id == f"graph:{run_id}"
    kinds = ("runner_baseline_recorded", "decision_answer_rejected")
    rows = (
        await session.execute(
            select(EventV2Model.event_type, func.count(), func.min(EventV2Model.timestamp))
            .where(graph_rows, EventV2Model.event_type.in_(kinds))
            .group_by(EventV2Model.event_type)
        )
    ).all()
    grouped = {kind: (int(count), timestamp) for kind, count, timestamp in rows}
    starts, first_at = grouped.get("runner_baseline_recorded", (0, None))
    rejections, _ = grouped.get("decision_answer_rejected", (0, None))
    by_execution: dict[str, tuple[int, str | None]] = {}
    if execution_id is not None:
        execution_rows = (
            await session.execute(
                select(EventV2Model.event_type, func.count(), func.min(EventV2Model.timestamp))
                .where(
                    graph_rows,
                    EventV2Model.event_type.in_(kinds),
                    func.json_extract(EventV2Model.payload, "$.payload.execution_id")
                    == execution_id,
                )
                .group_by(EventV2Model.event_type)
            )
        ).all()
        by_execution = {
            str(kind): (int(count), str(timestamp) if timestamp is not None else None)
            for kind, count, timestamp in execution_rows
        }
    execution_starts, execution_at = by_execution.get("runner_baseline_recorded", (0, None))
    execution_rejections, _ = by_execution.get("decision_answer_rejected", (0, None))
    node_starts = 0
    if node_id is not None:
        node_starts = int(
            await session.scalar(
                select(func.count())
                .select_from(EventV2Model)
                .where(
                    graph_rows,
                    EventV2Model.event_type == "runner_baseline_recorded",
                    func.json_extract(EventV2Model.payload, "$.payload.node_id") == node_id,
                )
            )
            or 0
        )
    exhausted = await read_budget_exhausted_reason(session, run_id)
    return ExecutionBudgetState(
        policy=policy,
        runner_starts=starts,
        rejected_answers=rejections,
        execution_starts=execution_starts,
        execution_rejected_answers=execution_rejections,
        node_runner_starts=node_starts,
        first_start_at=datetime.fromisoformat(first_at) if first_at is not None else None,
        execution_started_at=datetime.fromisoformat(execution_at)
        if execution_at is not None
        else None,
        exhausted_reason=str(exhausted) if exhausted is not None else None,
        batch_deadline_at=admission.batch_deadline_at if admission is not None else None,
        batch_runner_starts=admission.batch_runner_starts if admission is not None else 0,
        batch_rejected_answers=admission.batch_rejected_answers if admission is not None else 0,
    )


async def read_budget_exhausted_reason(session: AsyncSession, run_id: str) -> str | None:
    """Read the durable stop cause without guessing the current wall clock."""
    reason_column = func.json_extract(EventV2Model.payload, "$.payload.reason")
    exhausted = await session.scalar(
        select(reason_column)
        .where(
            EventV2Model.aggregate_id == f"graph:{run_id}",
            EventV2Model.event_type == "command_rejected",
            reason_column.like(f"{GRAPH_BUDGET_EXHAUSTED}:%"),
        )
        .order_by(EventV2Model.position)
        .limit(1)
    )
    if exhausted is None:
        exhausted = await session.scalar(
            select(func.json_extract(EventV2Model.payload, "$.error_message"))
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "agent_error",
                func.json_extract(EventV2Model.payload, "$.error_type")
                == "GraphExecutionBudgetExhaustedError",
            )
            .order_by(EventV2Model.position)
            .limit(1)
        )
    return str(exhausted) if exhausted is not None else None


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
    execution_budget: GraphExecutionBudget | None = None
    remaining_rejected_answer_allowance: StrictInt | None = Field(default=None, ge=0)
    budget_exhausted_reason: StrictStr | None = None
