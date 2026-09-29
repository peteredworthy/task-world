"""Internal legacy database mutation helpers.

These helpers mutate read-model tables directly and are kept for narrowly
scoped compatibility tests and migration-era utilities. Runtime workflow paths
should use events_v2 command handlers and projectors instead.
"""

import uuid
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db.access.repositories import run_model_to_domain, run_to_model
from orchestrator.db.orm.models import (
    ClarificationRequestModel,
    ClarificationResponseModel,
    RunModel,
)
from orchestrator.state.errors import RunNotFoundError
from orchestrator.state.models import Run
from orchestrator.workflow import ClarificationRequest, ClarificationResponse


async def save_run(session: AsyncSession, run: Run) -> Run:
    """Persist a Run via session.merge for internal legacy compatibility tests."""
    model = run_to_model(run)
    merged = await session.merge(model)
    await session.flush()
    return run_model_to_domain(merged)


async def delete_run(session: AsyncSession, run_id: str) -> None:
    """Delete a run by ID. Raises RunNotFoundError if not found."""
    result = await session.execute(select(RunModel).where(RunModel.id == run_id))
    model = result.scalar_one_or_none()
    if model is None:
        raise RunNotFoundError(run_id)
    await session.delete(model)
    await session.flush()


def merge_token_usage_into_run(
    run_model: Any,
    *,
    gen_ai_usage_input_tokens: int | None = None,
    gen_ai_usage_output_tokens: int | None = None,
    gen_ai_usage_cache_read_input_tokens: int | None = None,
    duration_ms: int | None = None,
    num_actions: int | None = None,
    token_usage_by_model: Any = None,
) -> None:
    """Append immutable execution usage and accumulate independent run timing facts.

    The graph dispatch path calls this through an injected usage callback.
    No-op when ``run_model`` is None.
    """
    if run_model is None:
        return
    if duration_ms is not None:
        run_model.total_duration_ms = (run_model.total_duration_ms or 0) + duration_ms
    if num_actions is not None:
        run_model.total_num_actions = (run_model.total_num_actions or 0) + num_actions

    if token_usage_by_model is not None and len(token_usage_by_model) > 0:
        existing = cast("list[dict[str, Any]]", run_model.token_usage_by_model or [])
        executions = [
            usage.model_dump(mode="json") if hasattr(usage, "model_dump") else dict(usage)
            for usage in token_usage_by_model
        ]
        run_model.token_usage_by_model = [*existing, *executions]


async def update_parent_oversight_facts(
    session: AsyncSession,
    run_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Merge oversight facts directly for internal legacy compatibility tests."""
    from orchestrator.db.projections.run_state import merge_oversight_patch

    result = await session.execute(select(RunModel).where(RunModel.id == run_id))
    run_model = result.scalar_one_or_none()
    if run_model is None:
        return {}
    current_state: dict[str, Any] = dict(run_model.oversight_state or {})
    merged = merge_oversight_patch(current_state, patch)
    run_model.oversight_state = merged  # delegation-boundary: ignore
    await session.flush()
    return merged


async def create_clarification_request(
    session: AsyncSession,
    request: ClarificationRequest,
) -> ClarificationRequest:
    """Persist a new clarification request."""
    model = ClarificationRequestModel(
        id=request.id,
        run_id=request.run_id,
        task_id=request.task_id,
        attempt_num=request.attempt_num,
        questions=[q.model_dump(mode="json") for q in request.questions],
        created_at=request.created_at,
        responded_at=request.responded_at,
    )
    session.add(model)
    await session.flush()
    return request


async def persist_clarification_response(
    session: AsyncSession,
    response: ClarificationResponse,
) -> None:
    """Save a clarification response and mark the request as responded."""
    model = ClarificationResponseModel(
        id=str(uuid.uuid4()),
        request_id=response.request_id,
        answers=[a.model_dump(mode="json") for a in response.answers],
        responded_by=response.answers[0].answered_by if response.answers else "unknown",
        responded_at=response.responded_at,
    )
    session.add(model)

    result = await session.execute(
        select(ClarificationRequestModel).where(ClarificationRequestModel.id == response.request_id)
    )
    request_model = result.scalar_one_or_none()
    if request_model:
        request_model.responded_at = response.responded_at

    await session.flush()
