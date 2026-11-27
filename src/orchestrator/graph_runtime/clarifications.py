"""Graph-owned clarification writes and task-scoped readback."""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from orchestrator.db import EventV2Model

from orchestrator.graph import (
    Actor,
    ActorKind,
    ClarificationValue,
    ClarificationIdentityAmbiguousError,
    EventEnvelope,
    GraphContinuationIdentity,
    build_projection,
    clarifications_for_task,
    decide_graph_continuation_request,
    pending_clarification_for_task,
    node_payload_view,
    leases_view,
    node_attempts_view,
    pending_clarifications_view,
    run_state,
    serialize_event_payload,
    validate_emitted_event_type,
)
from orchestrator.graph_runtime.lifecycle_acceptance import read_graph_continuation_facts
from orchestrator.graph_runtime.store import GraphEventStore, graph_aggregate_id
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
    session: AsyncSession, run_id: str, task_id: str, *, step_id: str | None = None
) -> tuple[ClarificationValue, ...]:
    projection = build_projection(await GraphEventStore(session).read_clarification_events(run_id))
    try:
        return clarifications_for_task(projection, task_id, step_id=step_id)
    except ClarificationIdentityAmbiguousError as error:
        raise ClarificationConflictError(str(error)) from error


async def read_pending_graph_clarifications(
    session: AsyncSession, run_id: str
) -> tuple[ClarificationValue, ...]:
    events = await GraphEventStore(session).read_clarification_events(run_id)
    pending = pending_clarifications_view(build_projection(events))
    return await _without_superseded_executions(session, run_id, pending, events)


async def _without_superseded_executions(
    session: AsyncSession,
    run_id: str,
    pending: tuple[ClarificationValue, ...],
    events: list[EventEnvelope],
) -> tuple[ClarificationValue, ...]:
    if not pending:
        return ()
    request_positions = {
        str(event.payload["request_id"]): event.position
        for event in events
        if event.event_type == "clarification_requested"
    }
    grant = aliased(EventV2Model)
    request = aliased(EventV2Model)
    request_id = func.json_extract(request.payload, "$.payload.request_id")
    newer_grant = (
        select(grant.position)
        .where(
            grant.aggregate_id == request.aggregate_id,
            grant.event_type == "lease_granted",
            grant.version > request.version,
            func.json_extract(grant.payload, "$.payload.node_id")
            == func.json_extract(request.payload, "$.payload.node_id"),
            func.json_extract(grant.payload, "$.payload.execution_id")
            != func.json_extract(request.payload, "$.payload.execution_id"),
        )
        .exists()
    )
    # One bounded result set covers every request, including replacements
    # whose leases have since been released.
    superseded = set(
        (
            await session.execute(
                select(request_id).where(
                    request.aggregate_id == graph_aggregate_id(run_id),
                    request.event_type == "clarification_requested",
                    request.version >= min(request_positions[item.request_id] for item in pending),
                    request_id.in_([item.request_id for item in pending]),
                    newer_grant,
                )
            )
        ).scalars()
    )
    return tuple(item for item in pending if item.request_id not in superseded)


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
    owner = node_payload_view(projection, node_id)
    if owner is None:
        raise ClarificationConflictError("clarification ownership has no asking node")
    if not isinstance(owner.get("task_id"), str) or not isinstance(owner.get("step_id"), str):
        raise ClarificationConflictError(
            "clarification asking node has ambiguous task/step ownership"
        )
    if owner.get("task_id") != task_id or owner.get("step_id") != step_id:
        raise ClarificationConflictError("clarification ownership does not match asking node")
    active_leases = [
        lease
        for lease in leases_view(projection).values()
        if lease.node_id == node_id and lease.state == "active"
    ]
    if len(active_leases) != 1 or active_leases[0].execution_id != execution_id:
        raise ClarificationConflictError(
            "clarification execution ownership does not match active lease"
        )
    expires_at = active_leases[0].expires_at
    if (
        expires_at is not None
        and datetime.fromisoformat(expires_at.replace("Z", "+00:00")) <= requested_at
    ):
        raise ClarificationConflictError("clarification execution lease has expired")
    canonical_attempt = node_attempts_view(projection).get(node_id)
    if canonical_attempt is None or canonical_attempt != attempt_num:
        raise ClarificationConflictError(
            "clarification attempt ownership does not match asking node"
        )
    try:
        pending = pending_clarification_for_task(projection, task_id, step_id=step_id)
    except ClarificationIdentityAmbiguousError as error:
        raise ClarificationConflictError(str(error)) from error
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


async def _stage_graph_clarification_answer(
    session: AsyncSession,
    signal_queue: SignalQueue,
    *,
    run_id: str,
    task_id: str,
    request_id: str,
    answers: list[ClarificationAnswer],
    responded_by: str,
    responded_at: datetime,
    step_id: str | None = None,
    enqueue_resume: bool = True,
    allow_required_skip: bool = False,
    skipped: bool = False,
    skip_reason: str | None = None,
) -> bool:
    """Stage one accepted answer and its identified resume signal atomically."""
    store = GraphEventStore(session)
    projection, _, position = await store.load_projection_with_tail(
        run_id, persist_checkpoint=False
    )
    pending = next(
        (item for item in pending_clarifications_view(projection) if item.request_id == request_id),
        None,
    )
    current = await _without_superseded_executions(
        session,
        run_id,
        (pending,) if pending is not None else (),
        await store.read_clarification_events(run_id),
    )
    if (
        pending is None
        or not current
        or run_state(projection) in {"completed", "failed", "cancelled"}
        or pending.task_id != task_id
        or (step_id is not None and pending.step_id != step_id)
    ):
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
    validation_questions = (
        [question.model_copy(update={"required": False}) for question in questions]
        if allow_required_skip
        else questions
    )
    validate_clarification_answers(validation_questions, answers)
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
        "step_id": pending.step_id,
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
    return (
        await enqueue_graph_clarification_resume(session, signal_queue, run_id, request_id)
        if enqueue_resume
        else False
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
    step_id: str | None = None,
    skipped: bool = False,
    skip_reason: str | None = None,
) -> bool:
    """Accept an ordinary answer, retaining required-question validation."""
    return await _stage_graph_clarification_answer(
        session,
        signal_queue,
        run_id=run_id,
        task_id=task_id,
        step_id=step_id,
        request_id=request_id,
        answers=answers,
        responded_by=responded_by,
        responded_at=responded_at,
        skipped=skipped,
        skip_reason=skip_reason,
    )


async def skip_graph_clarification_for_resume(
    session: AsyncSession,
    signal_queue: SignalQueue,
    *,
    run_id: str,
    clarification: ClarificationValue,
    confirmed_at: datetime,
) -> None:
    """Record the operator-confirmed resume disposition, including required questions.

    The lifecycle service owns explicit confirmation and enqueues its identified
    operator resume. This operation never queues an additional continuation.
    """
    await _stage_graph_clarification_answer(
        session,
        signal_queue,
        run_id=run_id,
        task_id=clarification.task_id,
        step_id=clarification.step_id,
        request_id=clarification.request_id,
        answers=[],
        responded_by="operator",
        responded_at=confirmed_at,
        skipped=True,
        skip_reason="Operator confirmed resume without answering",
        enqueue_resume=False,
        allow_required_skip=True,
    )
