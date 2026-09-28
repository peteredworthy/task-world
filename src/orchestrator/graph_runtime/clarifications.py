"""Graph-owned clarification writes and task-scoped readback."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.graph import (
    Actor,
    ActorKind,
    ClarificationValue,
    EventEnvelope,
    GraphContinuationIdentity,
    build_projection,
    clarifications_for_task,
    decide_graph_continuation_request,
    pending_clarification_for_task,
    pending_clarifications_view,
    serialize_event_payload,
    validate_emitted_event_type,
)
from orchestrator.graph_runtime.lifecycle_acceptance import read_graph_continuation_facts
from orchestrator.graph_runtime.store import GraphEventStore
from orchestrator.workflow import (
    ClarificationAnswer,
    ClarificationConflictError,
    ClarificationQuestion,
    ClarificationRequest,
    ClarificationResponse,
    ClarificationValidationError,
    SignalQueue,
    WorkflowSignal,
    compress_clarifications,
    validate_clarification_answers,
    validate_clarification_questions,
)


async def read_graph_clarifications(
    session: AsyncSession, run_id: str, task_id: str
) -> tuple[ClarificationValue, ...]:
    projection = build_projection(await GraphEventStore(session).read_clarification_events(run_id))
    return clarifications_for_task(projection, task_id)


async def read_pending_graph_clarifications(
    session: AsyncSession, run_id: str
) -> tuple[ClarificationValue, ...]:
    projection = build_projection(await GraphEventStore(session).read_clarification_events(run_id))
    return pending_clarifications_view(projection)


async def read_latest_graph_clarification_answer_id(
    session: AsyncSession, run_id: str
) -> str | None:
    """Find the latest accepted answer identity without reading unrelated events."""
    events = await GraphEventStore(session).read_clarification_events(run_id)
    return next(
        (
            str(event.payload["request_id"])
            for event in reversed(events)
            if event.event_type == "clarification_answered"
        ),
        None,
    )


async def enqueue_graph_clarification_resume(
    session: AsyncSession,
    signal_queue: SignalQueue,
    run_id: str,
    request_id: str,
) -> bool:
    """Enqueue continuation only for the identified accepted graph answer."""
    facts = await read_graph_continuation_facts(
        session, run_id, clarification_request_id=request_id
    )
    decision = decide_graph_continuation_request(
        facts,
        GraphContinuationIdentity(source="clarification_response", request_id=request_id),
    )
    if decision.disposition == "reject":
        return False
    await signal_queue.enqueue(
        run_id,
        WorkflowSignal.RESUME,
        {
            "source": "clarification_response",
            "clarification_request_id": request_id,
            "clarification_pause_position": decision.expected_pause_position,
            "clarification_pause_obligation_id": decision.identity.pause_obligation_id,
            "expected_pause_reason": decision.expected_pause_reason,
        },
    )
    return True


async def request_graph_clarification(
    session: AsyncSession,
    signal_queue: SignalQueue,
    *,
    run_id: str,
    node_id: str,
    task_id: str,
    step_id: str | None,
    execution_id: str,
    attempt_num: int,
    request_id: str,
    questions: list[ClarificationQuestion],
    requested_at: datetime,
) -> ClarificationRequest:
    """Stage the question event and its pause signal in one transaction."""
    validate_clarification_questions(questions)
    store = GraphEventStore(session)
    projection, _, position = await store.load_projection_with_tail(
        run_id, persist_checkpoint=False
    )
    pending = pending_clarification_for_task(projection, task_id)
    if pending is not None:
        if pending.node_id != node_id or pending.execution_id != execution_id:
            raise ClarificationConflictError(
                f"task {task_id} already has a pending clarification from another execution"
            )
        return ClarificationRequest(
            id=pending.request_id,
            run_id=run_id,
            task_id=task_id,
            attempt_num=pending.attempt_num,
            questions=[
                ClarificationQuestion.model_validate(question.model_dump(mode="json"))
                for question in pending.questions
            ],
            created_at=datetime.fromisoformat(pending.requested_at),
        )
    payload = {
        "request_id": request_id,
        "node_id": node_id,
        "task_id": task_id,
        "step_id": step_id,
        "execution_id": execution_id,
        "attempt_num": attempt_num,
        "questions": [question.model_dump(mode="json") for question in questions],
    }
    validate_emitted_event_type("graph_runtime_controller", "clarification_requested")
    event = EventEnvelope(
        event_id=f"clarification-request:{request_id}",
        run_id=run_id,
        position=-1,
        event_type="clarification_requested",
        schema_version=1,
        actor=Actor(kind=ActorKind.AGENT, node_id=node_id),
        causation_id=execution_id,
        correlation_id=request_id,
        timestamp=requested_at,
        payload=serialize_event_payload("clarification_requested", payload),
    )
    await store.append_events(run_id, position, [event], authoritative_projection=projection)
    await signal_queue.enqueue(
        run_id,
        WorkflowSignal.PAUSE,
        {"reason": "awaiting_user_input", "clarification_request_id": request_id},
    )
    return ClarificationRequest(
        id=request_id,
        run_id=run_id,
        task_id=task_id,
        attempt_num=attempt_num,
        questions=questions,
        created_at=requested_at,
    )


async def answer_graph_clarification(
    session: AsyncSession,
    signal_queue: SignalQueue,
    *,
    run_id: str,
    task_id: str,
    request_id: str,
    answers: list[ClarificationAnswer],
    responded_by: str,
    responded_at: datetime,
    skipped: bool = False,
    skip_reason: str | None = None,
) -> bool:
    """Stage one accepted answer and its identified resume signal atomically."""
    store = GraphEventStore(session)
    projection, _, position = await store.load_projection_with_tail(
        run_id, persist_checkpoint=False
    )
    pending = pending_clarification_for_task(projection, task_id)
    if pending is None or pending.request_id != request_id:
        raise ClarificationConflictError(
            f"clarification request {request_id} is not pending for task {task_id}"
        )
    questions = [
        ClarificationQuestion.model_validate(question.model_dump(mode="json"))
        for question in pending.questions
    ]
    if skipped:
        if skip_reason is None or not skip_reason.strip():
            raise ClarificationValidationError(
                "A skipped clarification requires a non-empty skip reason"
            )
        if any(not answer.skipped for answer in answers):
            raise ClarificationValidationError(
                "A skipped clarification cannot also contain answered questions"
            )
        answers_by_id = {answer.question_id: answer for answer in answers}
        if len(answers_by_id) != len(answers):
            raise ClarificationValidationError(
                "A skipped clarification contains duplicate question answers"
            )
        answers = [
            answers_by_id[question.id].model_copy(update={"skip_reason": skip_reason})
            if question.id in answers_by_id
            else ClarificationAnswer(
                question_id=question.id,
                answered_by=responded_by,
                answered_at=responded_at,
                skipped=True,
                skip_reason=skip_reason,
            )
            for question in questions
        ]
    elif skip_reason is not None:
        raise ClarificationValidationError(
            "skip_reason is only valid when the clarification is skipped"
        )
    validate_clarification_answers(questions, answers)
    request = ClarificationRequest(
        id=request_id,
        run_id=run_id,
        task_id=task_id,
        attempt_num=pending.attempt_num,
        questions=questions,
        created_at=datetime.fromisoformat(pending.requested_at),
    )
    response = ClarificationResponse(
        request_id=request_id, answers=answers, responded_at=responded_at
    )
    decisions = compress_clarifications(request, response)
    payload = {
        "request_id": request_id,
        "node_id": pending.node_id,
        "task_id": task_id,
        "answers": [answer.model_dump(mode="json") for answer in answers],
        "decisions": [decision.__dict__ for decision in decisions.decisions],
    }
    validate_emitted_event_type("graph_runtime_controller", "clarification_answered")
    event = EventEnvelope(
        event_id=f"clarification-answer:{request_id}",
        run_id=run_id,
        position=-1,
        event_type="clarification_answered",
        schema_version=1,
        actor=Actor(kind=ActorKind.HUMAN, id=responded_by),
        causation_id=request_id,
        correlation_id=request_id,
        timestamp=responded_at,
        payload=serialize_event_payload("clarification_answered", payload),
    )
    await store.append_events(run_id, position, [event], authoritative_projection=projection)
    return await enqueue_graph_clarification_resume(session, signal_queue, run_id, request_id)
