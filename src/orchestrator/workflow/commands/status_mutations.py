"""Command handlers for run/task status transitions and step-index rewind."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

from orchestrator.config.enums import AgentRunnerType, RunStatus, TaskStatus
from orchestrator.workflow.artifacts import observe_step_artifact_conditions
from orchestrator.workflow.legacy_policy import (
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    ManualSkipContinuationDecision,
    ManualSkipContinuationIdentity,
    decide_legacy_run,
    decide_manual_gate_skip,
    decide_start_fan_out_parent,
    has_fan_out_parent_role,
    legacy_run_event_from_decision,
    manual_gate_facts_from_run,
)
from orchestrator.workflow.events import (
    StepSkipped,
    TaskStatusChanged,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class ApplyLegacyRunAction(BaseModel):
    run_id: str
    action: LegacyRunAction
    reason: str | None = None
    error_detail: str | None = None
    physical_stop_complete: bool = False
    refresh_existing: bool = False
    terminal_effect_id: str | None = None
    timestamp: datetime


async def handle_legacy_run_action(
    cmd: ApplyLegacyRunAction,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
    preceding_events: "Sequence[WorkflowEvent]" = (),
) -> "list[WorkflowEvent]":
    """Decide against the current row and append under one database transaction.

    A conditional no-op UPDATE takes SQLite's writer reservation before event
    append. The row and event version then advance in the same transaction.
    A stale competing writer must reload and decide again.
    """
    from orchestrator.db import RunModel, RunRepository
    from orchestrator.workflow.engine.errors import InvalidTransitionError
    from orchestrator.workflow.engine.transitions import decide_run_completion

    reserved = await session.execute(
        update(RunModel)
        .where(RunModel.id == cmd.run_id, RunModel.execution_mode == "legacy")
        .values(updated_at=RunModel.updated_at)
        .returning(
            RunModel.status,
            RunModel.pause_reason,
            RunModel.last_error,
            RunModel.runner_type,
        )
    )
    row = reserved.one_or_none()
    if row is None:
        raise InvalidTransitionError("graph or missing run", cmd.action.value)
    session.expire_all()
    completion_verified = False
    if cmd.action == LegacyRunAction.COMPLETE:
        run = await RunRepository(session).get(cmd.run_id)
        completion_verified = decide_run_completion(run).action == LegacyRunAction.COMPLETE
    facts = LegacyRunFacts(
        status=RunStatus(row.status),
        pause_reason=row.pause_reason,
        last_error=row.last_error,
        executable_runner=(
            row.runner_type is not None
            and row.runner_type
            in {kind.value for kind in AgentRunnerType if kind != AgentRunnerType.RETIRED}
        ),
        all_steps_complete=completion_verified,
    )
    decision = decide_legacy_run(
        facts,
        cmd.action,
        LegacyRunContext(
            now=cmd.timestamp,
            reason=cmd.reason,
            error_detail=cmd.error_detail,
            physical_stop_complete=cmd.physical_stop_complete,
            refresh_existing=cmd.refresh_existing,
        ),
    )
    if not decision.accepted:
        raise InvalidTransitionError(facts.status.value, decision.reason or cmd.action.value)
    if decision.no_op:
        return []
    assert decision.new_status is not None
    event = legacy_run_event_from_decision(
        cmd.run_id,
        facts,
        decision,
        cmd.timestamp,
        terminal_effect_id=cmd.terminal_effect_id,
    )
    accepted_events = [*preceding_events, event]
    await event_store.append(accepted_events)
    return accepted_events


class SkipManualGateCommand(BaseModel):
    run_id: str
    step_id: str
    timestamp: datetime


@dataclass(frozen=True)
class SkipManualGateResult:
    """Accepted events and the one continuation they durably established."""

    events: tuple["WorkflowEvent", ...]
    continuation: ManualSkipContinuationDecision


async def handle_skip_manual_gate(
    cmd: SkipManualGateCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> SkipManualGateResult:
    """Apply one guarded manual skip and its consequent progression as a batch."""
    from orchestrator.config import RoutineConfig
    from orchestrator.db import RunModel, RunRepository
    from orchestrator.workflow.engine.errors import InvalidTransitionError
    from orchestrator.workflow.engine.transitions import (
        StepDecisionContext,
        decide_run_completion,
        decide_step_progression,
    )

    reserved = await session.execute(
        update(RunModel)
        .where(RunModel.id == cmd.run_id, RunModel.execution_mode == "legacy")
        .values(updated_at=RunModel.updated_at)
        .returning(RunModel.id)
    )
    if reserved.one_or_none() is None:
        raise InvalidTransitionError("graph or missing run", "skip manual gate")
    session.expire_all()
    run = await RunRepository(session).get(cmd.run_id)
    try:
        routine_config = (
            RoutineConfig.model_validate(run.routine_embedded)
            if run.routine_embedded is not None
            else None
        )
    except ValidationError:
        routine_config = None
    decision = decide_manual_gate_skip(manual_gate_facts_from_run(run, routine_config), cmd.step_id)
    if not decision.accepted or decision.step_index is None:
        raise InvalidTransitionError("manual gate", decision.reason or "skip rejected")
    run = run.model_copy(deep=True)
    step = run.steps[decision.step_index]
    step.skipped = True
    step.skip_reason = "manual_skip"
    step.completed = True
    accepted_progression_id = hashlib.sha256(
        (
            f"manual-skip:{cmd.run_id}:{step.id}:{decision.step_index}:{cmd.timestamp.isoformat()}"
        ).encode()
    ).hexdigest()
    skip_event = StepSkipped(
        timestamp=cmd.timestamp,
        run_id=cmd.run_id,
        step_index=decision.step_index,
        step_id=step.id,
        skip_reason="manual_skip",
        completed=True,
        current_step_index_after=decision.step_index + 1,
        accepted_progression_id=accepted_progression_id,
    )
    events = await handle_legacy_run_action(
        ApplyLegacyRunAction(
            run_id=cmd.run_id,
            action=LegacyRunAction.RESUME,
            timestamp=cmd.timestamp,
        ),
        event_store,
        session,
        preceding_events=(skip_event,),
    )
    run.status = RunStatus.ACTIVE
    run.pause_reason = None
    run.last_error = None
    run.current_step_index = decision.step_index + 1
    routine_config = None
    if run.routine_embedded is not None:
        try:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
        except ValidationError:
            pass

    progression = decide_step_progression(
        run,
        routine_config=routine_config,
        context=StepDecisionContext(
            now=cmd.timestamp,
            identity_seed=f"{cmd.run_id}:{cmd.step_id}:manual_skip",
            run_config=run.config,
            artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
        ),
    )
    if progression.events:
        await event_store.append(list(progression.events))
        events.extend(progression.events)
    continuation_action = progression.run_action
    if continuation_action is None:
        continuation_action = decide_run_completion(progression.run).action
    if continuation_action is not None and continuation_action not in {
        LegacyRunAction.COMPLETE,
        LegacyRunAction.FAIL,
    }:
        events.extend(
            await handle_legacy_run_action(
                ApplyLegacyRunAction(
                    run_id=cmd.run_id,
                    action=continuation_action,
                    reason=progression.run_reason,
                    error_detail=progression.run_error,
                    physical_stop_complete=True,
                    timestamp=cmd.timestamp,
                ),
                event_store,
                session,
            )
        )
    accepted_events = tuple(events)
    identity = ManualSkipContinuationIdentity(
        run_id=cmd.run_id,
        skipped_step_id=step.id,
        skipped_step_index=decision.step_index,
        accepted_progression_id=accepted_progression_id,
        expected_current_step_index=progression.run.current_step_index,
    )
    if continuation_action in {LegacyRunAction.COMPLETE, LegacyRunAction.FAIL}:
        continuation = ManualSkipContinuationDecision(
            disposition="terminal_resolution",
            identity=identity,
            terminal_action=continuation_action,
        )
    elif continuation_action == LegacyRunAction.PAUSE and progression.run_reason == "manual_gate":
        continuation = ManualSkipContinuationDecision(
            disposition="paused_manual_gate",
            identity=identity,
        )
    else:
        continuation = ManualSkipContinuationDecision(
            disposition="physical_rearm",
            identity=identity,
        )
    return SkipManualGateResult(events=accepted_events, continuation=continuation)


class StartFanOutParentCommand(BaseModel):
    run_id: str
    task_id: str


async def handle_start_fan_out_parent(
    cmd: StartFanOutParentCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.config import RoutineConfig
    from orchestrator.db import RunModel, StepModel, TaskModel
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    row = (
        await session.execute(
            select(TaskModel, StepModel, RunModel)
            .join(StepModel, TaskModel.step_id == StepModel.id)
            .join(RunModel, StepModel.run_id == RunModel.id)
            .where(TaskModel.id == cmd.task_id, RunModel.id == cmd.run_id)
        )
    ).one_or_none()
    if row is None:
        raise InvalidTransitionError("missing task", "start fan-out")
    task, step, run = row
    if run.execution_mode != "legacy":
        raise InvalidTransitionError("graph lifecycle", "start fan-out")
    try:
        routine_config = (
            RoutineConfig.model_validate(run.routine_embedded)
            if run.routine_embedded is not None
            else None
        )
    except ValidationError:
        routine_config = None
    decision = decide_start_fan_out_parent(
        RunStatus(run.status),
        TaskStatus(task.status),
        is_fan_out_parent=has_fan_out_parent_role(
            routine_config,
            step_config_id=step.config_id,
            task_config_id=task.config_id,
            parent_task_id=task.parent_task_id,
        ),
    )
    if not decision.accepted:
        raise InvalidTransitionError(task.status, decision.reason or "start fan-out")
    if decision.no_op:
        return []
    assert decision.new_status is not None
    reserved = await session.execute(
        update(RunModel)
        .where(RunModel.id == cmd.run_id, RunModel.status == RunStatus.ACTIVE.value)
        .values(status=RunStatus.ACTIVE.value)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale run", "start fan-out")
    reserved_task = await session.execute(
        update(TaskModel)
        .where(TaskModel.id == cmd.task_id, TaskModel.status == task.status)
        .values(status=task.status)
    )
    if cast(CursorResult[Any], reserved_task).rowcount != 1:
        raise InvalidTransitionError("stale task", "start fan-out")
    event = TaskStatusChanged(
        run_id=cmd.run_id,
        event_type="task_status_changed",
        task_id=cmd.task_id,
        old_status=TaskStatus(task.status),
        new_status=decision.new_status,
    )
    await event_store.append([event])
    return [event]
