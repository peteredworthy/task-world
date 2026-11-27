"""Explicit settlement and durable stop ownership for a fixed model batch."""

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.deps import get_session
from orchestrator.api.routers.model_evaluation import (
    get_evaluation_clock,
    read_model_evaluation_result,
)
from orchestrator.db import commit_with_event_outbox
from orchestrator.graph_runtime import (
    EvaluationAdmissionError,
    EvaluationRecordedVerdict,
    enforce_current_evaluation_protocol,
    GraphEventStore,
    inspect_execution_resource_settlement,
    read_evaluation_batch_results,
    read_graph_lifecycle_view,
    record_evaluation_case_verdict,
)


router = APIRouter(prefix="/api/runs/reliable-plan-evaluation", tags=["model-evaluation"])


class EvaluationRecordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.post("/results/{run_id}/record", response_model=EvaluationRecordedVerdict)
async def record_model_evaluation_result(
    run_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
    request: EvaluationRecordRequest | None = None,
) -> EvaluationRecordedVerdict:
    """Compute a protected verdict; missing ownership can only stop the batch."""
    del request
    # Keep the graph position, finalization receipt and persisted verdict in
    # one SQLite write transaction. Immutable Git objects are read by the
    # protected evaluator while concurrent graph writers wait.
    await session.execute(text("BEGIN IMMEDIATE"))
    lifecycle = await read_graph_lifecycle_view(session, run_id)
    if lifecycle.status not in {"completed", "paused", "failed", "cancelled"}:
        raise HTTPException(
            status_code=409, detail="evaluation case is not settled; no verdict recorded"
        )
    projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
    resource_violations = await inspect_execution_resource_settlement(
        session,
        run_id=run_id,
        projection=projection,
    )
    try:
        verdict = await read_model_evaluation_result(run_id, session, clock)
        verdict = enforce_current_evaluation_protocol(verdict, projection)
        if resource_violations:
            verdict = verdict.model_copy(
                update={
                    "passed": False,
                    "violations": tuple(dict.fromkeys((*verdict.violations, *resource_violations))),
                }
            )
        receipt = await record_evaluation_case_verdict(
            session,
            run_id=run_id,
            now=clock(),
            verdict=verdict,
        )
    except (EvaluationAdmissionError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await commit_with_event_outbox(session)
    return receipt


@router.get("/batches/{reference}/results")
async def model_evaluation_batch_results(
    reference: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
) -> dict[str, Any]:
    try:
        return await read_evaluation_batch_results(session, reference=reference, now=clock())
    except (EvaluationAdmissionError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
