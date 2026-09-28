"""Clarification API endpoints."""

from datetime import datetime

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.ext.asyncio import AsyncSession

import logging

from orchestrator.api.deps import (
    get_run_repository,
    get_session,
    get_signal_transport,
    get_workflow_service,
)
from orchestrator.api.schemas.clarifications import (
    ClarificationAnswerSchema,
    ClarificationHistoryItem,
    ClarificationHistoryResponse,
    ClarificationQuestionSchema,
    ClarificationRequestResponse,
    CreateClarificationRequest,
    PendingActionSchema,
    RespondToClarificationRequest,
)
from orchestrator.api.schemas.tasks import TransitionResponse
from orchestrator.db import RunRepository, commit_with_event_outbox
from orchestrator.graph import ClarificationValue
from orchestrator.graph_runtime import (
    answer_graph_clarification,
    read_graph_clarifications,
    read_pending_graph_clarifications,
    StaleProjectionError,
)
from orchestrator.state.errors import TaskNotFoundError
from orchestrator.workflow import (
    ClarificationAnswer,
    ClarificationQuestion,
    ClarificationConflictError,
    SignalQueue,
    SignalTransport,
)
from orchestrator.workflow.service import WorkflowService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/runs", tags=["clarifications"])


def _graph_clarification_response(
    run_id: str, request: ClarificationValue
) -> ClarificationRequestResponse:
    return ClarificationRequestResponse(
        id=request.request_id,
        run_id=run_id,
        task_id=request.task_id,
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


# Pause reasons that mean a run is parked *specifically* to await a
# clarification / user action. The clarification-response endpoint only
# auto-resumes a PAUSED run when its pause_reason is one of these.
#
# The executor loop stamps ``awaiting_user_input`` whenever a task is
# PENDING_USER_ACTION (i.e. a clarification is outstanding); ``awaiting_
# clarification`` is the historical/legacy synonym. A fan-out child paused
# because its parent is awaiting input carries the ``parent_`` prefix, which is
# stripped before the membership check (mirrors _is_startup_recoverable_pause_
# reason in api/app.py).
_CLARIFICATION_PAUSE_REASONS = frozenset(
    {
        "awaiting_user_input",
        "awaiting_clarification",
    }
)


def _is_clarification_pause_reason(reason: str | None) -> bool:
    """True when a PAUSED run was parked to await clarification / user action.

    Resuming for another pause reason can release an unrelated legacy gate.
    Graph clarification resumes use canonical graph policy and cannot reopen
    a failed graph without an identified operator request.
    """
    if reason is None:
        return False
    return reason.removeprefix("parent_") in _CLARIFICATION_PAUSE_REASONS


def is_clarification_pause_reason(reason: str | None) -> bool:
    return _is_clarification_pause_reason(reason)


def _get_current_user() -> str:
    """Get the current user.

    For now, returns a fixed user ID. In the future, this will be extracted
    from the JWT claims when auth is enabled.
    """
    # TODO: Extract from JWT claims when auth is enabled
    return "user"


async def get_current_user() -> str:
    """Dependency to get the current user."""
    return _get_current_user()


@router.post(
    "/{run_id}/tasks/{task_id}/clarifications",
    response_model=ClarificationRequestResponse,
)
async def create_clarification(
    run_id: str,
    task_id: str,
    request: CreateClarificationRequest,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    user: Annotated[str, Depends(get_current_user)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
) -> ClarificationRequestResponse:
    """Builder submits questions needing answers.

    Transitions the task to PENDING_USER_ACTION and creates a clarification
    request that the user must respond to before work can continue.

    Args:
        run_id: The run ID
        task_id: The task ID
        request: The clarification request containing questions
        service: The workflow service
        user: The current user (from auth)

    Returns:
        The created clarification request
    """
    run = await repo.get(run_id)
    if run.execution_mode == "graph":
        raise HTTPException(
            status_code=409,
            detail="Graph clarification requests must come from the asking node's runner callback",
        )
    try:
        questions = [
            ClarificationQuestion(
                id=q.id,
                question=q.question,
                context=q.context,
                options=q.options,
                question_type=q.question_type,
                allow_other=q.allow_other,
                required=q.required,
                min=q.min,
                max=q.max,
                placeholder=q.placeholder,
            )
            for q in request.questions
        ]
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    result = await service.request_clarification(run_id, task_id, questions)
    return ClarificationRequestResponse(
        id=result.id,
        run_id=result.run_id,
        task_id=result.task_id,
        attempt_num=result.attempt_num,
        questions=[
            ClarificationQuestionSchema(
                id=q.id,
                question=q.question,
                context=q.context,
                options=q.options,
                question_type=q.question_type,
                allow_other=q.allow_other,
                required=q.required,
                min=q.min,
                max=q.max,
                placeholder=q.placeholder,
            )
            for q in result.questions
        ],
        created_at=result.created_at,
        responded_at=result.responded_at,
    )


@router.get(
    "/{run_id}/tasks/{task_id}/clarifications/pending",
    response_model=ClarificationRequestResponse | None,
)
async def get_pending_clarification(
    run_id: str,
    task_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ClarificationRequestResponse | None:
    """Get pending clarification request for a task.

    Returns the pending clarification request if one exists, otherwise None.

    Args:
        run_id: The run ID
        task_id: The task ID
        service: The workflow service

    Returns:
        The pending clarification request, or None if there isn't one
    """
    run = await repo.get(run_id)
    if run.execution_mode == "graph":
        requests = await read_graph_clarifications(session, run_id, task_id)
        pending = next(
            (request for request in reversed(requests) if request.responded_at is None), None
        )
        return _graph_clarification_response(run_id, pending) if pending is not None else None
    result = await service.get_pending_clarification(run_id, task_id)
    if result is None:
        return None
    return ClarificationRequestResponse(
        id=result.id,
        run_id=result.run_id,
        task_id=result.task_id,
        attempt_num=result.attempt_num,
        questions=[
            ClarificationQuestionSchema(
                id=q.id,
                question=q.question,
                context=q.context,
                options=q.options,
                question_type=q.question_type,
                allow_other=q.allow_other,
                required=q.required,
                min=q.min,
                max=q.max,
                placeholder=q.placeholder,
            )
            for q in result.questions
        ],
        created_at=result.created_at,
        responded_at=result.responded_at,
    )


@router.get(
    "/{run_id}/tasks/{task_id}/clarifications",
    response_model=ClarificationHistoryResponse,
)
async def get_clarification_history(
    run_id: str,
    task_id: str,
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ClarificationHistoryResponse:
    """Get full clarification history for a task in ascending creation order.

    Returns all clarification rounds (pending and answered).
    Pending rounds appear with response=null.

    Args:
        run_id: The run ID
        task_id: The task ID
        repo: The run repository

    Returns:
        ClarificationHistoryResponse with items in ascending creation order

    Raises:
        404 if run_id or task_id not found
    """
    run = await repo.get(run_id)  # raises RunNotFoundError → 404
    if run.execution_mode == "graph":
        graph_history = await read_graph_clarifications(session, run_id, task_id)
        return ClarificationHistoryResponse(
            items=[
                ClarificationHistoryItem(
                    request=_graph_clarification_response(run_id, item),
                    response=(
                        RespondToClarificationRequest(
                            answers=[
                                ClarificationAnswerSchema.model_validate(
                                    answer.model_dump(mode="json")
                                )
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
    # Validate task_id belongs to this run
    task_found = any(task.id == task_id for step in run.steps for task in step.tasks)
    if not task_found:
        raise TaskNotFoundError(run_id, task_id)

    history = await repo.get_clarification_history(run_id, task_id)

    items: list[ClarificationHistoryItem] = []
    for req, resp in history:
        request_schema = ClarificationRequestResponse(
            id=req.id,
            run_id=req.run_id,
            task_id=req.task_id,
            attempt_num=req.attempt_num,
            questions=[
                ClarificationQuestionSchema(
                    id=q.id,
                    question=q.question,
                    context=q.context,
                    options=q.options,
                    question_type=q.question_type,
                    allow_other=q.allow_other,
                    required=q.required,
                    min=q.min,
                    max=q.max,
                    placeholder=q.placeholder,
                )
                for q in req.questions
            ],
            created_at=req.created_at,
            responded_at=req.responded_at,
        )
        response_schema: RespondToClarificationRequest | None = None
        if resp is not None:
            response_schema = RespondToClarificationRequest(
                answers=[
                    ClarificationAnswerSchema(
                        question_id=a.question_id,
                        selected_option=a.selected_option,
                        free_text=a.free_text,
                        selected_options=a.selected_options,
                        skipped=a.skipped,
                        skip_reason=a.skip_reason,
                    )
                    for a in resp.answers
                ],
            )
        items.append(ClarificationHistoryItem(request=request_schema, response=response_schema))

    return ClarificationHistoryResponse(items=items)


@router.post(
    "/{run_id}/tasks/{task_id}/clarifications/{request_id}/respond",
    response_model=TransitionResponse,
)
async def respond_to_clarification(
    run_id: str,
    task_id: str,
    request_id: str,
    request: RespondToClarificationRequest,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    user: Annotated[str, Depends(get_current_user)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
    signal_transport: Annotated[SignalTransport, Depends(get_signal_transport)],
) -> TransitionResponse:
    """Human submits answers to clarification questions.

    Saves the answers and transitions the task back to BUILDING so the agent
    can continue work with the provided information.

    Args:
        run_id: The run ID
        task_id: The task ID
        request_id: The clarification request ID
        request: The answers to the clarification questions
        service: The workflow service
        user: The current user (from auth)

    Returns:
        The transition result
    """
    from datetime import datetime, timezone

    answers = [
        ClarificationAnswer(
            question_id=a.question_id,
            selected_option=a.selected_option,
            free_text=a.free_text,
            answered_by=user,
            answered_at=datetime.now(timezone.utc),
            selected_options=a.selected_options,
            skipped=a.skipped,
            skip_reason=a.skip_reason,
        )
        for a in request.answers
    ]
    run = await repo.get(run_id)
    if run.execution_mode == "graph":
        try:
            await answer_graph_clarification(
                session,
                SignalQueue(signal_transport),
                run_id=run_id,
                task_id=task_id,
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
    try:
        result = await service.respond_to_clarification(
            run_id,
            task_id,
            request_id,
            answers,
            user,
            skipped=request.skipped,
            skip_reason=request.skip_reason,
        )
    except StaleDataError:
        raise HTTPException(status_code=409, detail="Concurrent modification — please retry")
    # Re-fetch run after clarification response to get up-to-date status
    # Queueing even while ACTIVE closes the fast-response race where the PAUSE
    # signal is durable but has not yet been consumed. FIFO consumption then
    # applies PAUSE followed by RESUME, with the consumer as sole state writer.
    if await service.enqueue_clarification_resume(run_id, request_id):
        logger.info(f"API: Enqueued resume for run {run_id} after clarification response")
    return TransitionResponse(
        success=result.success,
        new_status=result.new_status.value,
        error=result.error,
    )


@router.get("/{run_id}/pending-actions", response_model=list[PendingActionSchema])
async def get_pending_actions(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[PendingActionSchema]:
    """List all pending user actions for a run.

    Returns a list of all tasks that require user action (either clarification
    or approval), along with the necessary data to display and respond to them.

    Args:
        run_id: The run ID
        service: The workflow service

    Returns:
        List of pending actions
    """
    run = await repo.get(run_id)
    if run.execution_mode == "graph":
        pending = await read_pending_graph_clarifications(session, run_id)
        return [
            PendingActionSchema(
                task_id=item.task_id,
                step_id=item.step_id or item.task_id,
                action_type="clarification",
                clarification_request=_graph_clarification_response(run_id, item),
            )
            for item in pending
        ]
    actions = await service.get_pending_actions(run_id)
    result: list[PendingActionSchema] = []

    for action in actions:
        action_schema = PendingActionSchema(
            task_id=action["task_id"],
            step_id=action["step_id"],
            action_type=action["action_type"],
            approval_prompt=action.get("approval_prompt"),
            summary_artifact=action.get("summary_artifact"),
            is_gate_approval=action.get("is_gate_approval", False),
            details=action.get("details"),
        )

        # Add clarification request if present
        if "clarification_request" in action:
            clarif_dict = action["clarification_request"]
            action_schema.clarification_request = ClarificationRequestResponse(
                id=clarif_dict["id"],
                run_id=clarif_dict["run_id"],
                task_id=clarif_dict["task_id"],
                attempt_num=clarif_dict["attempt_num"],
                questions=[ClarificationQuestionSchema(**q) for q in clarif_dict["questions"]],
                created_at=clarif_dict["created_at"],
                responded_at=clarif_dict.get("responded_at"),
            )

        result.append(action_schema)

    return result
