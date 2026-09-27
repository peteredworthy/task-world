"""Command handlers for task attempts, oversight facts, and fan-out operations."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, ConfigDict, Field

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

from orchestrator.config.enums import RunStatus, TaskStatus
from orchestrator.workflow.legacy_policy import (
    FanOutResetFacts,
    LegacyTaskRunAction,
    decide_reset_fan_out_children,
    decide_retry_fan_out_child,
    legacy_fan_out_reset_event_from_decision,
)
from orchestrator.workflow.commands.task_run_admission import reserve_legacy_task_run
from orchestrator.workflow.events import (
    AttemptUpdated,
    FanOutChildrenCreated,
    FanOutChildRetried,
    ParentOversightFactsUpdated,
    RunMetadataUpdated,
    StepIndexRewound,
    TaskAttemptCreated,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class CreateTaskAttemptCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    task_id: str
    attempt_id: str
    attempt_num: int
    started_at: datetime
    runner_type: str | None = None
    agent_model: str | None = None


async def handle_create_task_attempt(
    cmd: CreateTaskAttemptCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.db import RunRepository, TaskModel
    from orchestrator.workflow.engine import (
        TaskAction,
        TaskDecisionContext,
        decide_task_transition,
    )
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    run = await RunRepository(session).get(cmd.run_id)
    await reserve_legacy_task_run(session, run, LegacyTaskRunAction.START_ATTEMPT)
    task = next(
        (task for step in run.steps for task in step.tasks if task.id == cmd.task_id),
        None,
    )
    if task is None:
        raise InvalidTransitionError("missing task", "start task attempt")
    decision = decide_task_transition(
        task,
        TaskAction.START_BUILDING,
        TaskDecisionContext(now=cmd.started_at, new_attempt_id=cmd.attempt_id),
    )
    if not decision.accepted or decision.task.current_attempt != cmd.attempt_num:
        raise InvalidTransitionError(task.status.value, decision.reason or "start task attempt")
    reserved = await session.execute(
        update(TaskModel)
        .where(
            TaskModel.id == cmd.task_id,
            TaskModel.status == task.status.value,
            TaskModel.current_attempt == task.current_attempt,
        )
        .values(current_attempt=task.current_attempt)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale task", "start task attempt")
    event = TaskAttemptCreated(
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        attempt_id=cmd.attempt_id,
        attempt_num=cmd.attempt_num,
        runner_type=cmd.runner_type,
        agent_model=cmd.agent_model,
        new_task_status=decision.task.status,
    )
    await event_store.append([event])
    return [event]


class UpdateLatestAttemptCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    task_id: str
    attempt_id: str
    output_lines: list[str] | None = None
    error: str | None = None
    outcome: str | None = None
    builder_prompt: str | None = None
    verifier_prompt: str | None = None
    verifier_comment: str | None = None
    grade_snapshot: list[dict[str, Any]] | None = None
    completed_at: str | None = None
    paused_at: str | None = None
    clear_paused_state: bool = False
    auto_verify_results: list[dict[str, Any]] | None = None
    action_log: Any | None = None
    token_usage_by_model: list[dict[str, Any]] | None = None
    gen_ai_usage_input_tokens: int | None = None
    gen_ai_usage_output_tokens: int | None = None
    gen_ai_usage_cache_read_input_tokens: int | None = None
    duration_ms: int | None = None
    num_actions: int | None = None
    agent_runner_type: str | None = None
    agent_model: str | None = None
    agent_settings: dict[str, Any] | None = None
    start_commit: str | None = None
    end_commit: str | None = None


async def handle_update_latest_attempt(
    cmd: UpdateLatestAttemptCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = AttemptUpdated(
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        attempt_id=cmd.attempt_id,
        output_lines=cmd.output_lines,
        error=cmd.error,
        outcome=cmd.outcome,
        builder_prompt=cmd.builder_prompt,
        verifier_prompt=cmd.verifier_prompt,
        verifier_comment=cmd.verifier_comment,
        grade_snapshot=cmd.grade_snapshot,
        completed_at=cmd.completed_at,
        paused_at=cmd.paused_at,
        clear_paused_state=cmd.clear_paused_state,
        auto_verify_results=cmd.auto_verify_results,
        action_log=cmd.action_log,
        token_usage_by_model=cmd.token_usage_by_model,
        gen_ai_usage_input_tokens=cmd.gen_ai_usage_input_tokens,
        gen_ai_usage_output_tokens=cmd.gen_ai_usage_output_tokens,
        gen_ai_usage_cache_read_input_tokens=cmd.gen_ai_usage_cache_read_input_tokens,
        duration_ms=cmd.duration_ms,
        num_actions=cmd.num_actions,
        agent_runner_type=cmd.agent_runner_type,
        agent_model=cmd.agent_model,
        agent_settings=cmd.agent_settings,
        start_commit=cmd.start_commit,
        end_commit=cmd.end_commit,
    )
    await event_store.append([event])
    return [event]


class UpdateRunMetadataCommand(BaseModel):
    run_id: str
    runner_config_delta: dict[str, Any] = Field(default_factory=dict)


async def handle_update_run_metadata(
    cmd: UpdateRunMetadataCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunMetadataUpdated(
        run_id=cmd.run_id,
        runner_config_delta=cmd.runner_config_delta,
    )
    await event_store.append([event])
    return [event]


class UpdateParentOversightFactsCommand(BaseModel):
    run_id: str
    patch: dict[str, Any] = Field(default_factory=dict)


async def handle_update_parent_oversight_facts(
    cmd: UpdateParentOversightFactsCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = ParentOversightFactsUpdated(
        run_id=cmd.run_id,
        patch=cmd.patch,
    )
    await event_store.append([event])
    return [event]


class RecordTaskRevertedCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    task_id: str
    new_attempt_id: str
    reverted_at: datetime
    agent_settings: dict[str, Any] = Field(default_factory=dict)


async def handle_record_task_reverted(
    cmd: RecordTaskRevertedCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.db import RunRepository, TaskModel
    from orchestrator.workflow.engine import (
        TaskAction,
        TaskDecisionContext,
        decide_task_transition,
        task_reverted_event_from_decision,
    )
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    run = await RunRepository(session).get(cmd.run_id)
    await reserve_legacy_task_run(session, run, LegacyTaskRunAction.REVERT_PHASE)
    task = next(
        (task for step in run.steps for task in step.tasks if task.id == cmd.task_id),
        None,
    )
    if task is None:
        raise InvalidTransitionError("missing task", "revert phase")
    decision = decide_task_transition(
        task,
        TaskAction.REVERT_PHASE_START,
        TaskDecisionContext(now=cmd.reverted_at, new_attempt_id=cmd.new_attempt_id),
    )
    if not decision.accepted:
        raise InvalidTransitionError(task.status.value, decision.reason or "revert phase")
    next_attempt = decision.task.attempts[-1]
    next_attempt.agent_runner_type = run.agent_runner_type
    next_attempt.agent_model = run.agent_runner_config.get("model")
    next_attempt.agent_settings = cmd.agent_settings
    reserved = await session.execute(
        update(TaskModel)
        .where(
            TaskModel.id == cmd.task_id,
            TaskModel.status == task.status.value,
            TaskModel.current_attempt == task.current_attempt,
        )
        .values(current_attempt=task.current_attempt)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale task", "revert phase")
    event = task_reverted_event_from_decision(cmd.run_id, task, decision, cmd.reverted_at)
    await event_store.append([event])
    return [event]


class CreateFanOutChildrenCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    step_id: str
    parent_task_id: str
    children: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])


async def handle_create_fan_out_children(
    cmd: CreateFanOutChildrenCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.config import RoutineConfig
    from orchestrator.db import RunModel, RunRepository, StepModel, TaskModel
    from orchestrator.workflow.engine.errors import InvalidTransitionError
    from orchestrator.workflow.engine.transitions import (
        FanOutExpansionFacts,
        decide_fan_out_expansion,
    )
    from .status_mutations import StartFanOutParentCommand, handle_start_fan_out_parent

    row = (
        await session.execute(
            select(TaskModel, StepModel, RunModel)
            .join(StepModel, TaskModel.step_id == StepModel.id)
            .join(RunModel, StepModel.run_id == RunModel.id)
            .where(TaskModel.id == cmd.parent_task_id, RunModel.id == cmd.run_id)
        )
    ).one_or_none()
    if row is None:
        raise InvalidTransitionError("missing parent", "create fan-out children")
    _, _, run = row
    reserved_run = await session.execute(
        update(RunModel)
        .where(
            RunModel.id == cmd.run_id,
            RunModel.execution_mode == run.execution_mode,
            RunModel.status == run.status,
        )
        .values(updated_at=run.updated_at)
    )
    if cast(CursorResult[Any], reserved_run).rowcount != 1:
        raise InvalidTransitionError("stale run", "create fan-out children")
    session.expire_all()
    domain_run = await RunRepository(session).get(cmd.run_id)
    domain_step = next((item for item in domain_run.steps if item.id == cmd.step_id), None)
    domain_parent = next(
        (task for item in domain_run.steps for task in item.tasks if task.id == cmd.parent_task_id),
        None,
    )
    existing_children = tuple(
        task.id
        for item in domain_run.steps
        for task in item.tasks
        if task.parent_task_id == cmd.parent_task_id
    )
    has_accepted_expansion = any(
        event.event_type == "fan_out_children_created"
        and json.loads(event.payload).get("parent_task_id") == cmd.parent_task_id
        for event in await event_store.get_stream(cmd.run_id)
    )
    child_ids = [child.get("id") for child in cmd.children]
    valid_child_ids = tuple(child_id if isinstance(child_id, str) else "" for child_id in child_ids)
    colliding = (
        tuple(await session.scalars(select(TaskModel.id).where(TaskModel.id.in_(valid_child_ids))))
        if valid_child_ids
        else ()
    )
    routine = (
        RoutineConfig.model_validate(domain_run.routine_embedded)
        if domain_run.routine_embedded is not None
        else None
    )
    step_config = (
        next((item for item in routine.steps if item.id == domain_step.config_id), None)
        if routine is not None and domain_step is not None
        else None
    )
    task_config = (
        next((item for item in step_config.tasks if item.id == domain_parent.config_id), None)
        if step_config is not None and domain_parent is not None
        else None
    )
    decision = decide_fan_out_expansion(
        FanOutExpansionFacts(
            execution_mode=domain_run.execution_mode,
            run_status=domain_run.status,
            parent_status=domain_parent.status if domain_parent is not None else None,
            parent_is_root=domain_parent is not None and domain_parent.parent_task_id is None,
            step_matches=domain_step is not None and domain_parent in domain_step.tasks,
            has_routine=routine is not None,
            has_fan_out_config=task_config is not None and task_config.fan_out is not None,
            has_worktree=bool(domain_run.worktree_path),
            has_accepted_expansion=has_accepted_expansion,
            existing_child_ids=existing_children,
            proposed_child_ids=valid_child_ids,
            colliding_child_ids=colliding,
        )
    )
    if not decision.accepted:
        raise InvalidTransitionError("fan-out expansion", decision.reason or "rejected")
    if decision.no_op:
        return []
    parent_events = await handle_start_fan_out_parent(
        StartFanOutParentCommand(run_id=cmd.run_id, task_id=cmd.parent_task_id),
        event_store,
        session,
    )
    event = FanOutChildrenCreated(
        run_id=cmd.run_id,
        step_id=cmd.step_id,
        parent_task_id=cmd.parent_task_id,
        children=cmd.children,
    )
    await event_store.append([event])
    return [*parent_events, event]


class ResetFanOutChildrenCommand(BaseModel):
    run_id: str
    parent_task_id: str


async def handle_reset_fan_out_children(
    cmd: ResetFanOutChildrenCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.db import RunModel, StepModel, TaskModel
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    row = (
        await session.execute(
            select(TaskModel, RunModel)
            .join(StepModel, TaskModel.step_id == StepModel.id)
            .join(RunModel, StepModel.run_id == RunModel.id)
            .where(TaskModel.id == cmd.parent_task_id, RunModel.id == cmd.run_id)
        )
    ).one_or_none()
    if row is None:
        raise InvalidTransitionError("missing parent", "reset fan-out children")
    parent, run = row
    if run.execution_mode != "legacy" or parent.parent_task_id is not None:
        raise InvalidTransitionError("graph or child task", "reset fan-out children")
    children = (
        await session.scalars(
            select(TaskModel).where(TaskModel.parent_task_id == cmd.parent_task_id)
        )
    ).all()
    decision = decide_reset_fan_out_children(
        FanOutResetFacts(
            run_status=RunStatus(run.status),
            parent_status=TaskStatus(parent.status),
            child_statuses=tuple(TaskStatus(child.status) for child in children),
        )
    )
    if not decision.accepted:
        raise InvalidTransitionError(parent.status, decision.reason or "reset fan-out children")
    reserved_run = await session.execute(
        update(RunModel)
        .where(
            RunModel.id == cmd.run_id,
            RunModel.execution_mode == "legacy",
            RunModel.status == run.status,
        )
        .values(status=run.status)
    )
    if cast(CursorResult[Any], reserved_run).rowcount != 1:
        raise InvalidTransitionError("stale run", "reset fan-out children")
    for task in (parent, *children):
        reserved_task = await session.execute(
            update(TaskModel)
            .where(
                TaskModel.id == task.id,
                TaskModel.status == task.status,
                TaskModel.current_attempt == task.current_attempt,
            )
            .values(current_attempt=task.current_attempt)
        )
        if cast(CursorResult[Any], reserved_task).rowcount != 1:
            raise InvalidTransitionError("stale task", "reset fan-out children")
    event = legacy_fan_out_reset_event_from_decision(cmd.run_id, cmd.parent_task_id, decision)
    await event_store.append([event])
    return [event]


class RetryFanOutChildCommand(BaseModel):
    run_id: str
    child_task_id: str


async def handle_retry_fan_out_child(
    cmd: RetryFanOutChildCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    from orchestrator.db import RunModel, StepModel, TaskModel
    from orchestrator.workflow.engine.errors import InvalidTransitionError

    row = (
        await session.execute(
            select(TaskModel, StepModel, RunModel)
            .join(StepModel, TaskModel.step_id == StepModel.id)
            .join(RunModel, StepModel.run_id == RunModel.id)
            .where(TaskModel.id == cmd.child_task_id, RunModel.id == cmd.run_id)
        )
    ).one_or_none()
    if row is None:
        raise InvalidTransitionError("missing child", "retry fan-out child")
    child, step, run = row
    if run.execution_mode != "legacy":
        raise InvalidTransitionError("graph lifecycle", "retry fan-out child")
    decision = decide_retry_fan_out_child(
        RunStatus(run.status),
        TaskStatus(child.status),
        child.parent_task_id,
        step.order_index,
    )
    if not decision.accepted or decision.target_step_index is None:
        raise InvalidTransitionError(child.status, decision.reason or "retry fan-out child")
    reserved = await session.execute(
        update(RunModel)
        .where(
            RunModel.id == cmd.run_id,
            RunModel.status == run.status,
            RunModel.current_step_index == run.current_step_index,
        )
        .values(status=run.status)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale run", "retry fan-out child")
    reserved_child = await session.execute(
        update(TaskModel)
        .where(TaskModel.id == cmd.child_task_id, TaskModel.status == TaskStatus.FAILED.value)
        .values(status=TaskStatus.FAILED.value)
    )
    if cast(CursorResult[Any], reserved_child).rowcount != 1:
        raise InvalidTransitionError("stale child", "retry fan-out child")
    events: list[WorkflowEvent] = [
        FanOutChildRetried(
            run_id=cmd.run_id,
            child_task_id=cmd.child_task_id,
            step_order_index=decision.target_step_index,
        ),
        StepIndexRewound(
            run_id=cmd.run_id,
            target_step_index=decision.target_step_index,
        ),
    ]
    await event_store.append(events)
    return events
