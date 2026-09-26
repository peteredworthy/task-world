"""Pure human-gate eligibility and guarded recording of accepted approval facts."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

from orchestrator.config import GateType, RoutineConfig, RunStatus
from orchestrator.db import RunModel, StepModel
from orchestrator.workflow.engine.errors import InvalidTransitionError
from orchestrator.workflow.events import StepHumanApprovalRecorded

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class StepApprovalFacts(BaseModel):
    """Authoritative facts relevant to approving one legacy step gate."""

    model_config = ConfigDict(frozen=True)

    execution_mode: str
    run_status: RunStatus
    current_step_index: int
    step_id: str
    step_index: int
    step_completed: bool
    has_human_gate: bool


class StepApprovalDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    accepted: bool
    reason: str | None = None


def decide_step_human_approval(
    facts: StepApprovalFacts, *, approved_by: str, approved_at: datetime
) -> StepApprovalDecision:
    """Accept only the current human gate of a nonterminal legacy run."""
    if not approved_by.strip() or approved_at.tzinfo is None:
        return StepApprovalDecision(
            accepted=False, reason="approval identity and time are required"
        )
    if facts.execution_mode != "legacy":
        return StepApprovalDecision(accepted=False, reason="graph lifecycle")
    if facts.run_status not in {RunStatus.DRAFT, RunStatus.ACTIVE, RunStatus.PAUSED}:
        return StepApprovalDecision(accepted=False, reason="run is not approvable")
    if facts.step_completed or facts.current_step_index != facts.step_index:
        return StepApprovalDecision(accepted=False, reason="step is not the current gate")
    if not facts.has_human_gate:
        return StepApprovalDecision(accepted=False, reason="step has no human approval gate")
    return StepApprovalDecision(accepted=True)


class RecordStepHumanApprovalCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    step_id: str
    approved_by: str = Field(min_length=1)
    approved_at: datetime
    comment: str | None = None


async def handle_record_step_human_approval(
    cmd: RecordStepHumanApprovalCommand,
    event_store: SqliteEventStore,
    session: AsyncSession,
) -> list[WorkflowEvent]:
    """Reload, decide, and reserve the current run/step before appending."""
    run = await session.scalar(select(RunModel).where(RunModel.id == cmd.run_id))
    if run is None:
        raise InvalidTransitionError("missing run", "approve step")
    steps = (
        await session.scalars(
            select(StepModel).where(StepModel.run_id == cmd.run_id).order_by(StepModel.order_index)
        )
    ).all()
    requested = next((step for step in steps if step.id == cmd.step_id), None)
    if requested is None:
        raise InvalidTransitionError("missing step", "approve step")
    actionable_index = run.current_step_index
    while actionable_index < len(steps) and steps[actionable_index].completed:
        actionable_index += 1
    has_human_gate = False
    if run.routine_embedded is not None:
        routine = RoutineConfig.model_validate(run.routine_embedded)
        step_config = next((step for step in routine.steps if step.id == requested.config_id), None)
        has_human_gate = (
            step_config is not None
            and step_config.gate is not None
            and step_config.gate.type == GateType.HUMAN_APPROVAL
        )
    decision = decide_step_human_approval(
        StepApprovalFacts(
            execution_mode=run.execution_mode,
            run_status=RunStatus(run.status),
            current_step_index=actionable_index,
            step_id=requested.id,
            step_index=requested.order_index,
            step_completed=bool(requested.completed),
            has_human_gate=has_human_gate,
        ),
        approved_by=cmd.approved_by,
        approved_at=cmd.approved_at,
    )
    if not decision.accepted:
        raise InvalidTransitionError(run.status, decision.reason or "approve step")
    reserved_run = await session.execute(
        update(RunModel)
        .where(
            RunModel.id == cmd.run_id,
            RunModel.execution_mode == run.execution_mode,
            RunModel.status == run.status,
            RunModel.current_step_index == run.current_step_index,
        )
        .values(updated_at=run.updated_at)
    )
    if cast(CursorResult[Any], reserved_run).rowcount != 1:
        raise InvalidTransitionError("stale run", "approve step")
    reserved_step = await session.execute(
        update(StepModel)
        .where(
            StepModel.id == requested.id,
            StepModel.run_id == cmd.run_id,
            StepModel.completed == requested.completed,
        )
        .values(completed=requested.completed)
    )
    if cast(CursorResult[Any], reserved_step).rowcount != 1:
        raise InvalidTransitionError("stale step", "approve step")
    event = StepHumanApprovalRecorded(
        run_id=cmd.run_id,
        step_id=cmd.step_id,
        approved_by=cmd.approved_by,
        approved_at=cmd.approved_at,
        comment=cmd.comment,
    )
    await event_store.append([event])
    return [event]
