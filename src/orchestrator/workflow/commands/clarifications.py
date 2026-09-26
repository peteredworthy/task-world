"""Command handlers for clarification request state."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field
from sqlalchemy import text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import OperationalError

from orchestrator.time_utils import format_utc_datetime
from orchestrator.workflow.agent.clarifications import ClarificationConflictError
from orchestrator.workflow.events import (
    ApprovalDecision,
    ClarificationRequested,
    ClarificationResponded,
)
from orchestrator.workflow.engine import TaskAction, TaskDecisionContext, decide_task_transition
from orchestrator.workflow.commands.task_run_admission import reserve_legacy_task_run
from orchestrator.workflow.legacy_policy import LegacyTaskRunAction


async def _load_task(
    session: "AsyncSession",
    run_id: str,
    task_id: str,
    action: LegacyTaskRunAction,
    execution_mode: str,
) -> tuple[Any, Any]:
    from orchestrator.db import RunRepository
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    run = await RunRepository(session).get(run_id)
    if execution_mode == "legacy":
        await reserve_legacy_task_run(session, run, action)
    for step in run.steps:
        for task in step.tasks:
            if task.id == task_id:
                return step, task
    raise InvalidTransitionError("missing task", task_id)


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class RecordClarificationRequestCommand(BaseModel):
    run_id: str
    task_id: str
    request_id: str
    questions: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    requested_at: datetime
    execution_mode: str = "legacy"


async def handle_record_clarification_request(
    cmd: RecordClarificationRequestCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    _, task = await _load_task(
        session,
        cmd.run_id,
        cmd.task_id,
        LegacyTaskRunAction.REQUEST_CLARIFICATION,
        cmd.execution_mode,
    )
    decision = decide_task_transition(
        task,
        TaskAction.REQUEST_CLARIFICATION,
        TaskDecisionContext(now=cmd.requested_at, request_id=cmd.request_id),
    )
    if not decision.accepted:
        raise ClarificationConflictError(decision.reason or "clarification request rejected")
    claim_statement = text(
        "UPDATE tasks SET current_attempt = current_attempt "
        "WHERE id = :task_id AND status = 'building' "
        "AND current_attempt = :current_attempt "
        "AND pending_action_type IS NULL AND pending_clarification_id IS NULL "
        "AND EXISTS (SELECT 1 FROM steps AS step "
        "JOIN runs AS run ON run.id = step.run_id "
        "WHERE step.id = tasks.step_id AND step.run_id = :run_id "
        "AND run.execution_mode = :execution_mode "
        "AND (:execution_mode = 'graph' OR run.status = 'active'))"
    )
    claim_result = None
    for attempt in range(2):
        try:
            claim_result = await session.execute(
                claim_statement,
                {
                    "task_id": cmd.task_id,
                    "run_id": cmd.run_id,
                    "current_attempt": task.current_attempt,
                    "execution_mode": cmd.execution_mode,
                },
            )
            break
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 1:
                raise
            await session.rollback()
    claimed_rows = cast(CursorResult[Any], claim_result).rowcount if claim_result is not None else 0
    if claimed_rows != 1:
        raise ClarificationConflictError(
            f"Task {cmd.task_id} already has a pending clarification request"
        )

    event = ClarificationRequested(
        timestamp=cmd.requested_at,
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        request_id=cmd.request_id,
        attempt_num=task.current_attempt,
        question_count=len(cmd.questions),
        questions=cmd.questions,
    )
    await event_store.append([event])
    return [event]


class RecordClarificationResponseCommand(BaseModel):
    run_id: str
    task_id: str
    request_id: str
    response_id: str
    answers: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    responded_by: str
    responded_at: datetime
    run_config_delta: dict[str, Any] = Field(default_factory=dict)
    execution_mode: str = "legacy"


async def handle_record_clarification_response(
    cmd: RecordClarificationResponseCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    _, task = await _load_task(
        session,
        cmd.run_id,
        cmd.task_id,
        LegacyTaskRunAction.RESPOND_CLARIFICATION,
        cmd.execution_mode,
    )
    if task.pending_clarification_id != cmd.request_id:
        raise ClarificationConflictError("clarification request is no longer current")
    decision = decide_task_transition(
        task, TaskAction.RESUME_CLARIFICATION, TaskDecisionContext(now=cmd.responded_at)
    )
    if not decision.accepted:
        raise ClarificationConflictError(decision.reason or "clarification response rejected")
    claim_statement = text(
        "UPDATE clarification_requests SET responded_at = :responded_at "
        "WHERE id = :request_id AND run_id = :run_id AND task_id = :task_id "
        "AND responded_at IS NULL AND EXISTS ("
        "SELECT 1 FROM tasks AS task JOIN steps AS step ON step.id = task.step_id "
        "JOIN runs AS run ON run.id = step.run_id "
        "WHERE task.id = :task_id AND step.run_id = :run_id "
        "AND run.execution_mode = :execution_mode "
        "AND (:execution_mode = 'graph' OR run.status IN ('active', 'paused')) "
        "AND task.status = 'pending_user_action' "
        "AND task.current_attempt = :current_attempt "
        "AND task.pending_action_type = 'clarification' "
        "AND task.pending_clarification_id = :request_id)"
    )
    params = {
        # ``text()`` bind parameters have no SQLAlchemy datetime type, so
        # passing a datetime reaches sqlite3's deprecated implicit adapter.
        # Persist the same explicit UTC representation used by the projector.
        "responded_at": format_utc_datetime(cmd.responded_at),
        "request_id": cmd.request_id,
        "run_id": cmd.run_id,
        "task_id": cmd.task_id,
        "current_attempt": task.current_attempt,
        "execution_mode": cmd.execution_mode,
    }
    claim_result = None
    for attempt in range(2):
        try:
            claim_result = await session.execute(claim_statement, params)
            break
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 1:
                raise
            # A concurrent responder may have committed after this session's
            # read snapshot was opened. Roll back that snapshot and retry the
            # conditional claim against current durable state.
            await session.rollback()
    claimed_rows = cast(CursorResult[Any], claim_result).rowcount if claim_result is not None else 0
    if claimed_rows != 1:
        raise ClarificationConflictError(
            f"Clarification request {cmd.request_id} is no longer pending"
        )

    event = ClarificationResponded(
        timestamp=cmd.responded_at,
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        request_id=cmd.request_id,
        response_id=cmd.response_id,
        answers=cmd.answers,
        responded_by=cmd.responded_by,
        responded_at=cmd.responded_at,
        new_status=decision.task.status,
        run_config_delta=cmd.run_config_delta,
    )
    await event_store.append([event])
    return [event]


class RecordApprovalDecisionCommand(BaseModel):
    run_id: str
    task_id: str
    step_id: str
    approved: bool
    comment: str | None = None
    decided_by: str
    decided_at: datetime
    new_attempt_id: str | None = None


async def handle_record_approval_decision(
    cmd: RecordApprovalDecisionCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> list[ApprovalDecision]:
    from orchestrator.db import TaskModel
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    step, task = await _load_task(
        session, cmd.run_id, cmd.task_id, LegacyTaskRunAction.DECIDE_APPROVAL, "legacy"
    )
    if step.id != cmd.step_id:
        raise InvalidTransitionError("wrong step", "approval decision")
    action = TaskAction.APPROVE if cmd.approved else TaskAction.REJECT
    decision = decide_task_transition(
        task,
        action,
        TaskDecisionContext(now=cmd.decided_at, new_attempt_id=cmd.new_attempt_id),
    )
    if not decision.accepted:
        raise InvalidTransitionError(task.status.value, decision.reason or action.value)
    reserved = await session.execute(
        update(TaskModel)
        .where(
            TaskModel.id == cmd.task_id,
            TaskModel.status == task.status.value,
            TaskModel.pending_action_type == "approval",
            TaskModel.current_attempt == task.current_attempt,
        )
        .values(current_attempt=task.current_attempt)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale approval", action.value)
    event = ApprovalDecision(
        timestamp=cmd.decided_at,
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        step_id=cmd.step_id,
        approved=cmd.approved,
        comment=cmd.comment,
        decided_by=cmd.decided_by,
        new_status=decision.task.status,
        current_attempt=decision.task.current_attempt,
        checklist=[item.model_dump(mode="json") for item in decision.task.checklist],
        attempt_snapshots=[attempt.model_dump(mode="json") for attempt in decision.task.attempts],
    )
    await event_store.append([event])
    return [event]
