"""Bounded graph runner history from canonical scalar event facts.

Read endpoints never replay checkpoints or load runner boundary manifests. A row
means a recorded runner baseline, not a legacy task attempt or a successful task.
Latest boundary facts distinguish witnessed completion, finalization and recovery.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model
from orchestrator.graph_runtime.store import graph_aggregate_id


class GraphExecutionUsage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    complete: bool
    recorded_models: int
    model: str | None = None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_output_tokens: int = 0
    duration_ms: int
    num_actions: int
    cost_usd: float | None = None


class GraphExecutionHistoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    execution_id: str
    node_id: str
    lease_id: str
    lease_generation: int
    started_at: datetime
    started_position: int
    latest_event_type: str
    latest_position: int
    observed_at: datetime
    disposition: str | None = None
    kind: str | None = None
    role: str | None = None
    step_id: str | None = None
    task_id: str | None = None
    task_region_id: str | None = None
    node_title: str | None = None
    usage: GraphExecutionUsage | None = None


class GraphExecutionHistoryPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    graph_position: int
    executions: tuple[GraphExecutionHistoryEntry, ...] = ()
    has_more: bool = False
    next_before: int | None = None


async def read_graph_execution_history(
    session: AsyncSession,
    run_id: str,
    *,
    limit: int = 50,
    before: int | None = None,
) -> GraphExecutionHistoryPage:
    """Return newest baselines first and at most one current boundary fact each.

    All queries return scalar columns with a bounded row count. The graph
    position pins the queries to one event prefix. The exclusive cursor
    pages by the baseline position, so repeated executions of one node remain
    distinct and appends do not shift older pages.
    """
    aggregate_id = graph_aggregate_id(run_id)
    position = int(
        await session.scalar(
            select(func.max(EventV2Model.version)).where(EventV2Model.aggregate_id == aggregate_id)
        )
        or 0
    )
    execution_id = func.json_extract(EventV2Model.payload, "$.payload.execution_id")
    node_id = func.json_extract(EventV2Model.payload, "$.payload.node_id")
    baselines = (
        select(
            execution_id.label("execution_id"),
            node_id.label("node_id"),
            func.json_extract(EventV2Model.payload, "$.payload.lease_id").label("lease_id"),
            func.json_extract(EventV2Model.payload, "$.payload.lease_generation").label(
                "lease_generation"
            ),
            EventV2Model.timestamp.label("started_at"),
            EventV2Model.version.label("started_position"),
            func.row_number()
            .over(partition_by=execution_id, order_by=EventV2Model.version)
            .label("rank"),
        )
        .where(
            EventV2Model.aggregate_id == aggregate_id,
            EventV2Model.event_type == "runner_baseline_recorded",
            EventV2Model.version <= position,
        )
        .subquery()
    )
    query = select(baselines).where(baselines.c.rank == 1)
    if before is not None:
        query = query.where(baselines.c.started_position < before)
    rows = list(
        (
            await session.execute(
                query.order_by(baselines.c.started_position.desc()).limit(limit + 1)
            )
        ).mappings()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    if not rows:
        return GraphExecutionHistoryPage(graph_position=position)

    latest = (
        select(
            execution_id.label("execution_id"),
            EventV2Model.event_type.label("latest_event_type"),
            EventV2Model.version.label("latest_position"),
            EventV2Model.timestamp.label("observed_at"),
            case(
                (EventV2Model.event_type == "task_builder_checkpointed", "builder_checkpointed"),
                else_=func.json_extract(EventV2Model.payload, "$.payload.disposition"),
            ).label("disposition"),
            func.row_number()
            .over(partition_by=execution_id, order_by=EventV2Model.version.desc())
            .label("rank"),
        )
        .where(
            EventV2Model.aggregate_id == aggregate_id,
            EventV2Model.version <= position,
            execution_id.in_([row["execution_id"] for row in rows]),
            EventV2Model.event_type.in_(
                (
                    "runner_baseline_recorded",
                    "runner_submission_staged",
                    "runner_close_requested",
                    "runner_execution_budget_exhausted",
                    "runner_completion_witnessed",
                    "runner_boundary_mismatch",
                    "runner_recovery_requested",
                    "runner_recovery_completed",
                    "runner_execution_finalized",
                    "task_builder_checkpointed",
                )
            ),
        )
        .subquery()
    )
    observations = {
        row["execution_id"]: dict(row)
        for row in (
            await session.execute(select(latest).where(latest.c.rank == 1).limit(limit))
        ).mappings()
    }

    metadata = (
        select(
            node_id.label("node_id"),
            *[
                func.json_extract(EventV2Model.payload, f"$.payload.{field}").label(field)
                for field in ("kind", "role", "step_id", "task_id", "task_region_id")
            ],
            func.substr(func.json_extract(EventV2Model.payload, "$.payload.title"), 1, 512).label(
                "node_title"
            ),
            func.row_number()
            .over(partition_by=node_id, order_by=EventV2Model.version)
            .label("rank"),
        )
        .where(
            EventV2Model.aggregate_id == aggregate_id,
            EventV2Model.event_type == "node_created",
            EventV2Model.version <= position,
            node_id.in_([row["node_id"] for row in rows]),
        )
        .subquery()
    )
    nodes = {
        row["node_id"]: dict(row)
        for row in (
            await session.execute(select(metadata).where(metadata.c.rank == 1).limit(limit))
        ).mappings()
    }
    # Usage facts have immutable execution/index identities. Deduplicate them
    # before summing; retries of one node must not share or double-count usage.
    fields = (
        "usage_index",
        "usage_count",
        "model",
        "gen_ai_usage_input_tokens",
        "gen_ai_usage_output_tokens",
        "gen_ai_usage_cache_read_input_tokens",
        "gen_ai_usage_cache_creation_input_tokens",
        "gen_ai_usage_reasoning_output_tokens",
        "latency_ms",
        "num_actions",
        "cost_usd",
        "rate_missing",
    )
    usage_rows = (
        select(
            execution_id.label("execution_id"),
            *[
                func.json_extract(EventV2Model.payload, f"$.payload.{field}").label(field)
                for field in fields
            ],
            func.row_number()
            .over(
                partition_by=func.json_extract(EventV2Model.payload, "$.payload.usage_key"),
                order_by=EventV2Model.version,
            )
            .label("rank"),
        )
        .where(
            EventV2Model.aggregate_id == aggregate_id,
            EventV2Model.event_type == "node_usage_recorded",
            EventV2Model.version <= position,
            execution_id.in_([row["execution_id"] for row in rows]),
        )
        .subquery()
    )
    usage = usage_rows.c
    usage_query = (
        select(
            usage.execution_id,
            (func.count() == func.max(usage.usage_count)).label("complete"),
            func.count(func.distinct(usage.model)).label("recorded_models"),
            case(
                (func.count(func.distinct(usage.model)) == 1, func.min(usage.model)), else_=None
            ).label("model"),
            func.sum(usage.gen_ai_usage_input_tokens).label("input_tokens"),
            func.sum(usage.gen_ai_usage_output_tokens).label("output_tokens"),
            func.sum(usage.gen_ai_usage_cache_read_input_tokens).label("cache_read_tokens"),
            func.sum(usage.gen_ai_usage_cache_creation_input_tokens).label("cache_write_tokens"),
            func.sum(usage.gen_ai_usage_reasoning_output_tokens).label("reasoning_output_tokens"),
            func.sum(case((usage.usage_index == 0, usage.latency_ms), else_=0)).label(
                "duration_ms"
            ),
            func.sum(case((usage.usage_index == 0, usage.num_actions), else_=0)).label(
                "num_actions"
            ),
            case((func.max(usage.rate_missing) == 1, None), else_=func.sum(usage.cost_usd)).label(
                "cost_usd"
            ),
        )
        .where(usage.rank == 1)
        .group_by(usage.execution_id)
        .limit(limit)
    )
    usage_by_execution: dict[str, GraphExecutionUsage] = {}
    for usage_row in (await session.execute(usage_query)).mappings():
        values = dict(usage_row)
        owner = str(values.pop("execution_id"))
        usage_by_execution[owner] = GraphExecutionUsage.model_validate(values)
    entries: list[GraphExecutionHistoryEntry] = []
    for row in rows:
        values = {**row, **observations[row["execution_id"]], **nodes.get(row["node_id"], {})}
        values.pop("rank", None)
        values["usage"] = usage_by_execution.get(row["execution_id"])
        entries.append(GraphExecutionHistoryEntry.model_validate(values))
    return GraphExecutionHistoryPage(
        graph_position=position,
        executions=tuple(entries),
        has_more=has_more,
        next_before=entries[-1].started_position if has_more else None,
    )
