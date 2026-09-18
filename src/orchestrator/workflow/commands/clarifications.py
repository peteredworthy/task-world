"""Command handlers for clarification request state."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import OperationalError

from orchestrator.config.enums import TaskStatus
from orchestrator.time_utils import format_utc_datetime
from orchestrator.workflow.agent.clarifications import ClarificationConflictError
from orchestrator.workflow.events import (
    ApprovalDecision,
    ClarificationRequested,
    ClarificationResponded,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class RecordClarificationRequestCommand(BaseModel):
    run_id: str
    task_id: str
    request_id: str
    attempt_num: int
    questions: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    requested_at: datetime


async def handle_record_clarification_request(
    cmd: RecordClarificationRequestCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    claim_statement = text(
        "UPDATE tasks SET status = 'pending_user_action', "
        "pending_action_type = 'clarification', pending_clarification_id = :request_id "
        "WHERE id = :task_id AND status = 'building' "
        "AND pending_action_type IS NULL AND pending_clarification_id IS NULL "
        "AND EXISTS (SELECT 1 FROM steps AS step "
        "WHERE step.id = tasks.step_id AND step.run_id = :run_id)"
    )
    claim_result = None
    for attempt in range(2):
        try:
            claim_result = await session.execute(
                claim_statement,
                {"request_id": cmd.request_id, "task_id": cmd.task_id, "run_id": cmd.run_id},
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
        attempt_num=cmd.attempt_num,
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
    new_status: TaskStatus | str
    run_config_delta: dict[str, Any] = Field(default_factory=dict)


async def handle_record_clarification_response(
    cmd: RecordClarificationResponseCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    claim_statement = text(
        "UPDATE clarification_requests SET responded_at = :responded_at "
        "WHERE id = :request_id AND run_id = :run_id AND task_id = :task_id "
        "AND responded_at IS NULL AND EXISTS ("
        "SELECT 1 FROM tasks AS task JOIN steps AS step ON step.id = task.step_id "
        "WHERE task.id = :task_id AND step.run_id = :run_id "
        "AND task.status = 'pending_user_action' "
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
        new_status=cmd.new_status,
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
    new_status: TaskStatus | str
    current_attempt: int | None = None
    checklist: list[dict[str, Any]] | None = None
    attempt_snapshots: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])


async def handle_record_approval_decision(
    cmd: RecordApprovalDecisionCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = ApprovalDecision(
        timestamp=cmd.decided_at,
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        step_id=cmd.step_id,
        approved=cmd.approved,
        comment=cmd.comment,
        decided_by=cmd.decided_by,
        new_status=cmd.new_status,
        current_attempt=cmd.current_attempt,
        checklist=cmd.checklist,
        attempt_snapshots=cmd.attempt_snapshots,
    )
    await event_store.append([event])
    return [event]
