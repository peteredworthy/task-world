"""Graph clarification API endpoints."""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.deps import (
    get_graph_run_lifecycle_service,
    get_run_repository,
    get_session,
    get_signal_transport,
)
from orchestrator.api.schemas.clarifications import (
    ClarificationAnswerSchema,
    ClarificationHistoryItem,
    ClarificationHistoryResponse,
    ClarificationQuestionSchema,
    ClarificationRequestResponse,
    PendingActionSchema,
    RespondToClarificationRequest,
)
from orchestrator.api.schemas.tasks import TransitionResponse
from orchestrator.db import RunRepository, commit_with_event_outbox
from orchestrator.graph import ClarificationValue
from orchestrator.graph_runtime import (
    GraphRunLifecycleService,
    StaleProjectionError,
    answer_graph_clarification,
    read_graph_clarifications,
)
from orchestrator.workflow import (
    ClarificationAnswer,
    ClarificationConflictError,
    SignalQueue,
    SignalTransport,
)

router = APIRouter(prefix="/api/runs", tags=["clarifications"])


def _graph_clarification_response(
    run_id: str, request: ClarificationValue
) -> ClarificationRequestResponse:
    return ClarificationRequestResponse(
        id=request.request_id,
        run_id=run_id,
        task_id=request.task_id,
        step_id=request.step_id,
        node_id=request.node_id,
        execution_id=request.execution_id,
        attempt_num=request.attempt_num,
        questions=[
            ClarificationQuestionSchema.model_validate(question.model_dump(mode="json"))
            for question in request.questions
        ],
        created_at=datetime.fromisoformat(request.requested_at),
        responded_at=(
            datetime.fromisoformat(request.responded_at)
            if request.responded_at is not None
            else None
        ),
    )


async def get_current_user() -> str:
    """Return the current user until request authentication supplies an identity."""
    return "user"


@router.get(
    "/{run_id}/tasks/{task_id:path}/clarifications/pending",
    response_model=ClarificationRequestResponse | None,
)
async def get_pending_clarification(
    run_id: str,
    task_id: str,
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
    step_id: str | None = None,
) -> ClarificationRequestResponse | None:
    """Return the latest unanswered graph clarification for a task."""
    await repo.get(run_id)
    requests = await read_graph_clarifications(session, run_id, task_id, step_id=step_id)
    pending = next(
        (request for request in reversed(requests) if request.responded_at is None), None
    )
    return _graph_clarification_response(run_id, pending) if pending is not None else None


@router.get(
    "/{run_id}/tasks/{task_id:path}/clarifications",
    response_model=ClarificationHistoryResponse,
)
async def get_clarification_history(
    run_id: str,
    task_id: str,
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
    step_id: str | None = None,
) -> ClarificationHistoryResponse:
    """Return graph clarification rounds in creation order."""
    await repo.get(run_id)
    graph_history = await read_graph_clarifications(session, run_id, task_id, step_id=step_id)
    return ClarificationHistoryResponse(
        items=[
            ClarificationHistoryItem(
                request=_graph_clarification_response(run_id, item),
                response=(
                    RespondToClarificationRequest(
                        answers=[
                            ClarificationAnswerSchema.model_validate(answer.model_dump(mode="json"))
                            for answer in item.answers
                        ]
                    )
                    if item.answers is not None
                    else None
                ),
            )
            for item in graph_history
        ]
    )


@router.post(
    "/{run_id}/tasks/{task_id:path}/clarifications/{request_id}/respond",
    response_model=TransitionResponse,
)
async def respond_to_clarification(
    run_id: str,
    task_id: str,
    request_id: str,
    request: RespondToClarificationRequest,
    user: Annotated[str, Depends(get_current_user)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
    signal_transport: Annotated[SignalTransport, Depends(get_signal_transport)],
    step_id: str | None = None,
) -> TransitionResponse:
    """Record a graph clarification answer and enqueue its continuation."""
    answers = [
        ClarificationAnswer(
            question_id=answer.question_id,
            selected_option=answer.selected_option,
            free_text=answer.free_text,
            answered_by=user,
            answered_at=datetime.now(timezone.utc),
            selected_options=answer.selected_options,
            skipped=answer.skipped,
            skip_reason=answer.skip_reason,
        )
        for answer in request.answers
    ]
    await repo.get(run_id)
    try:
        await answer_graph_clarification(
            session,
            SignalQueue(signal_transport),
            run_id=run_id,
            task_id=task_id,
            step_id=step_id,
            request_id=request_id,
            answers=answers,
            responded_by=user,
            responded_at=datetime.now(timezone.utc),
            skipped=request.skipped,
            skip_reason=request.skip_reason,
        )
        await commit_with_event_outbox(session)
    except (ClarificationConflictError, StaleProjectionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return TransitionResponse(success=True, new_status="building", error=None)


@router.get("/{run_id}/pending-actions", response_model=list[PendingActionSchema])
async def get_pending_actions(
    run_id: str,
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
) -> list[PendingActionSchema]:
    """List current actionable graph clarifications and human decisions."""
    await repo.get(run_id)
    pending = await graph_service.read_actionable_actions(run_id)
    if pending is None:
        raise HTTPException(
            status_code=503, detail="Pending action readback unavailable or incomplete"
        )
    return [PendingActionSchema.model_validate(item) for item in pending]
