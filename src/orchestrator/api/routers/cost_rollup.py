"""Graph-node usage cost rollup endpoint."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.deps import get_session
from orchestrator.api.presenters import CostRollupCardinalityError, compute_cost_rollup
from orchestrator.api.schemas.cost_rollup import (
    CostRollupDimension,
    CostRollupFact,
    CostRollupFilters,
    CostRollupResponse,
    RunStatusFilter,
    SelectableRunnerTypeFilter,
)
from orchestrator.db import EventV2Model, RunModel, operational_run_predicate
from orchestrator.graph_runtime import graph_aggregate_id, read_graph_lifecycle_view

router = APIRouter(prefix="/api/runs", tags=["runs"])
MAX_ROLLUP_FACTS = 100_000


class CostRollupInputLimitError(ValueError):
    """Raw graph usage facts exceed the bounded rollup input workload."""


def _utc_isoformat(value: datetime) -> str:
    """Return the stable UTC representation used by graph event timestamps."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.astimezone(timezone.utc).isoformat()


async def load_cost_rollup_facts(
    session: AsyncSession,
    filters: CostRollupFilters,
    *,
    max_facts: int = MAX_ROLLUP_FACTS,
) -> list[CostRollupFact]:
    """Load canonical graph usage with lifecycle status filters."""
    statement = (
        select(RunModel.id, EventV2Model.timestamp, EventV2Model.payload)
        .join(
            EventV2Model,
            EventV2Model.aggregate_id == (literal(graph_aggregate_id("")) + RunModel.id),
        )
        .where(
            EventV2Model.event_type == "node_usage_recorded",
            operational_run_predicate(),
        )
        .order_by(EventV2Model.position)
    )
    if filters.runner_types:
        statement = statement.where(RunModel.runner_type.in_(filters.runner_types))
    if filters.start is not None:
        statement = statement.where(EventV2Model.timestamp >= _utc_isoformat(filters.start))
    if filters.end is not None:
        statement = statement.where(EventV2Model.timestamp < _utc_isoformat(filters.end))

    if filters.statuses:
        candidate_ids = (
            await session.scalars(
                statement.with_only_columns(RunModel.id)
                .order_by(None)
                .distinct()
                .limit(max_facts + 1)
            )
        ).all()
        if len(candidate_ids) > max_facts:
            raise CostRollupInputLimitError(
                f"cost rollup exceeds maximum of {max_facts} facts; narrow time range or filters"
            )
        selected_ids = [
            run_id
            for run_id in candidate_ids
            if (await read_graph_lifecycle_view(session, run_id)).status in filters.statuses
        ]
        if not selected_ids:
            return []
        statement = statement.where(RunModel.id.in_(selected_ids))

    result = await session.execute(statement.limit(max_facts + 1))
    rows = result.all()
    if len(rows) > max_facts:
        raise CostRollupInputLimitError(
            f"cost rollup exceeds maximum of {max_facts} facts; narrow time range or filters"
        )
    facts: list[CostRollupFact] = []
    for run_id, timestamp, payload in rows:
        decoded: object = json.loads(payload)
        if not isinstance(decoded, dict):
            raise ValueError(f"invalid graph usage event for run {run_id}")
        event = cast(dict[str, object], decoded)
        usage = event.get("payload", event)
        if not isinstance(usage, dict):
            raise ValueError(f"invalid graph usage event for run {run_id}")
        fact_data = dict(cast(dict[str, object], usage))
        fact_data["run_id"] = run_id
        fact_data["timestamp"] = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        facts.append(CostRollupFact.model_validate(fact_data))
    return facts


@router.get("/cost-rollup", response_model=CostRollupResponse)
async def get_cost_rollup(
    session: Annotated[AsyncSession, Depends(get_session)],
    group_by: Annotated[list[CostRollupDimension], Query()] = ["run"],
    status: Annotated[list[RunStatusFilter], Query()] = [],
    runner_type: Annotated[list[SelectableRunnerTypeFilter], Query()] = [],
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
) -> CostRollupResponse:
    """Return grouped usage and cost from graph events, never legacy cost records."""
    try:
        filters = CostRollupFilters(
            statuses=tuple(status),
            runner_types=tuple(runner_type),
            start=start,
            end=end,
        )
    except ValidationError as error:
        raise HTTPException(status_code=422, detail=jsonable_encoder(error.errors())) from error
    try:
        return compute_cost_rollup(await load_cost_rollup_facts(session, filters), tuple(group_by))
    except CostRollupInputLimitError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except CostRollupCardinalityError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
