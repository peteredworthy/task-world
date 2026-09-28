"""Unit tests for event-sourced command handlers using real SQLite."""

from __future__ import annotations


import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config.enums import TaskStatus
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.db import SqliteEventStore, StoredEvent
from orchestrator.db import AttemptModel, EventV2Model, RunModel, StepModel, TaskModel
from orchestrator.db import ProjectionRegistry, RunStateProjector
from orchestrator.state import (
    Attempt,
    ModelTokenUsage,
    Run,
    StepState,
    TaskState,
    TransitionTracker,
)
from orchestrator.workflow import (
    CreateFanOutChildrenCommand,
    CreateRunCommand,
    CreateTaskAttemptCommand,
    CreateTaskCommand,
    DeleteRunCommand,
    CompleteRunWorktreeCommitCommand,
    CompleteRunWorktreeResetCommand,
    FailRunWorktreeCreationCommand,
    FailRunWorktreeCommitCommand,
    FailRunWorktreeResetCommand,
    RecordTaskRevertedCommand,
    RequestRunWorktreeCreationCommand,
    RequestRunWorktreeCommitCommand,
    RequestRunWorktreeResetCommand,
    StepIndexRewound,
    UpdateLatestAttemptCommand,
    UpdateParentOversightFactsCommand,
    UpdateRunMetadataCommand,
    ApplyLegacyRunAction,
    LegacyRunAction,
    StartFanOutParentCommand,
    UpdateRunWorktreeCommand,
    build_create_run_command,
    handle_create_run,
    handle_create_task,
    handle_create_task_attempt,
    handle_delete_run,
    handle_complete_run_worktree_commit,
    handle_complete_run_worktree_reset,
    handle_fail_run_worktree_creation,
    handle_fail_run_worktree_commit,
    handle_fail_run_worktree_reset,
    handle_request_run_worktree_creation,
    handle_request_run_worktree_commit,
    handle_request_run_worktree_reset,
    handle_update_parent_oversight_facts,
    handle_update_run_metadata,
    handle_legacy_run_action,
    handle_start_fan_out_parent,
    handle_update_run_worktree,
)
from orchestrator.workflow import InvalidTransitionError


def _legacy_usage_snapshot(value: object) -> object:
    return value


NOW = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class CommandHarness:
    session: AsyncSession
    store: SqliteEventStore


@pytest.fixture
async def harness() -> AsyncGenerator[CommandHarness, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as session:
        registry = ProjectionRegistry()
        registry.register(RunStateProjector())
        store = SqliteEventStore(session)
        store.add_projection_listener(registry)
        yield CommandHarness(session=session, store=store)
    await engine.dispose()


async def _stored_events(session: AsyncSession) -> list[EventV2Model]:
    result = await session.execute(select(EventV2Model).order_by(EventV2Model.position))
    return list(result.scalars())


async def _assert_latest_event(
    session: AsyncSession,
    expected_type: str,
    expected_payload: dict[str, object],
) -> EventV2Model:
    events = await _stored_events(session)
    assert events
    stored = events[-1]
    assert stored.event_type == expected_type
    payload = json.loads(stored.payload)
    assert payload["event_type"] == expected_type
    for key, value in expected_payload.items():
        assert payload[key] == value
    return stored


async def _assert_latest_events(
    session: AsyncSession,
    expected_types: list[str],
) -> list[EventV2Model]:
    events = await _stored_events(session)
    tail = events[-len(expected_types) :]
    assert [event.event_type for event in tail] == expected_types
    return tail


async def _get_run(session: AsyncSession, run_id: str = "run-1") -> RunModel:
    result = await session.execute(select(RunModel).where(RunModel.id == run_id))
    return result.scalar_one()


async def _get_step(session: AsyncSession, step_id: str = "step-1") -> StepModel:
    result = await session.execute(select(StepModel).where(StepModel.id == step_id))
    return result.scalar_one()


async def _get_task(session: AsyncSession, task_id: str) -> TaskModel:
    result = await session.execute(select(TaskModel).where(TaskModel.id == task_id))
    return result.scalar_one()


async def _get_attempt(session: AsyncSession, attempt_id: str = "attempt-1") -> AttemptModel:
    result = await session.execute(select(AttemptModel).where(AttemptModel.id == attempt_id))
    return result.scalar_one()


async def _run_handler(
    harness: CommandHarness,
    handler: Callable[..., Awaitable[list[object]]],
    command: object,
) -> list[StoredEvent]:
    before = len(await _stored_events(harness.session))
    emitted = await handler(command, harness.store, harness.session)
    await harness.session.flush()
    after = await _stored_events(harness.session)
    assert len(after) == before + len(emitted)
    return [
        StoredEvent(
            position=event.position,
            aggregate_id=event.aggregate_id,
            event_type=event.event_type,
            payload=event.payload,
            timestamp=event.timestamp,
            version=event.version,
        )
        for event in after[before:]
    ]


async def _create_run(
    harness: CommandHarness, run_id: str = "run-1", execution_mode: str = "graph"
) -> None:
    await _run_handler(
        harness,
        handle_create_run,
        CreateRunCommand(
            run_id=run_id,
            routine_id="routine-1",
            project_path="/tmp/project",
            repo_name="repo-1",
            execution_mode=execution_mode,
            runner_type="cli_subprocess" if execution_mode == "legacy" else None,
            config={"feature": "command-tests"},
        ),
    )


async def _create_step(
    session: AsyncSession,
    run_id: str = "run-1",
    step_id: str = "step-1",
    order_index: int = 0,
    completed: bool = False,
) -> None:
    session.add(
        StepModel(
            id=step_id,
            run_id=run_id,
            config_id=f"S-{order_index + 1:02d}",
            title=f"Step {order_index + 1}",
            order_index=order_index,
            completed=completed,
        )
    )
    await session.flush()


async def _create_task(
    harness: CommandHarness,
    task_id: str = "task-1",
    step_id: str = "step-1",
    status: TaskStatus | None = None,
    parent_task_id: str | None = None,
) -> None:
    await _run_handler(
        harness,
        handle_create_task,
        CreateTaskCommand(
            run_id="run-1",
            task_id=task_id,
            step_id=step_id,
            step_index=0,
            config_id=task_id.upper(),
            title=f"Task {task_id}",
            complexity="standard",
            order_index=0,
            max_attempts=3,
            checklist=[{"id": "R1", "text": "pass"}],
            parent_task_id=parent_task_id,
        ),
    )
    if status is not None and status != TaskStatus.PENDING:
        await harness.session.execute(
            text("UPDATE tasks SET status = :status WHERE id = :task_id"),
            {"status": status.value, "task_id": task_id},
        )
        await harness.session.flush()


async def _create_base_run_step_task(
    harness: CommandHarness,
    task_status: TaskStatus | None = None,
    execution_mode: str = "graph",
) -> None:
    await _create_run(harness, execution_mode=execution_mode)
    await _create_step(harness.session)
    await _create_task(harness, status=task_status)
    if execution_mode == "legacy":
        run = await _get_run(harness.session)
        run.worktree_path = "/tmp/project"
        await harness.session.execute(
            text("UPDATE tasks SET checklist = :checklist WHERE id = :task_id"),
            {
                "checklist": '[{"req_id":"R1","desc":"pass","priority":"critical","status":"open"}]',
                "task_id": "task-1",
            },
        )


async def _start_legacy_run(harness: CommandHarness) -> None:
    await _run_handler(
        harness,
        handle_legacy_run_action,
        ApplyLegacyRunAction(run_id="run-1", action=LegacyRunAction.START, timestamp=NOW),
    )


async def _set_fan_out_routine(harness: CommandHarness) -> None:
    run = await _get_run(harness.session)
    run.routine_embedded = {
        "id": "routine-1",
        "name": "Fan-out test",
        "steps": [
            {
                "id": "S-01",
                "title": "Fan-out step",
                "tasks": [
                    {
                        "id": "TASK-1",
                        "title": "Parent",
                        "instructions": "Process items",
                        "fan_out": {
                            "input_glob": "input/*.md",
                            "output_pattern": "output/{{item_stem}}.md",
                            "per_item_prompt": "Process {{item_content}}",
                        },
                    }
                ],
            }
        ],
    }
    await harness.session.flush()


async def test_create_run_emits_event_and_projects_run(harness: CommandHarness) -> None:
    await _run_handler(
        harness,
        handle_create_run,
        CreateRunCommand(
            run_id="run-1",
            routine_id="routine-1",
            project_path="/tmp/project",
            repo_name="repo-1",
            config={"slice": "S-03"},
            run_snapshot={
                "id": "run-1",
                "repo_name": "repo-1",
                "status": "draft",
                "config": {"slice": "S-03"},
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": {"model": "gpt-5.3-codex"},
                "source_branch": "main",
                "steps": [],
            },
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_created",
        {
            "run_id": "run-1",
            "routine_id": "routine-1",
            "repo_name": "repo-1",
            "run_snapshot": {
                "id": "run-1",
                "repo_name": "repo-1",
                "status": "draft",
                "config": {"slice": "S-03"},
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": {"model": "gpt-5.3-codex"},
                "source_branch": "main",
                "steps": [],
            },
        },
    )
    run = await _get_run(harness.session)
    assert run.status == "draft"
    assert run.config == {"slice": "S-03"}
    assert run.runner_type == "cli_subprocess"
    assert run.runner_config == {"model": "gpt-5.3-codex"}
    assert run.source_branch == "main"
    assert run.current_step_index == 0


def test_build_create_run_command_preserves_initial_attempt_replay_fields() -> None:
    usage = ModelTokenUsage(
        model="gpt-test",
        gen_ai_usage_input_tokens=3,
        gen_ai_usage_output_tokens=5,
        cost_usd=0.00005375,
    )
    run_usage = ModelTokenUsage(
        model="gpt-run",
        gen_ai_usage_input_tokens=30,
        gen_ai_usage_output_tokens=50,
        cost_usd=0.000645,
    )
    created_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    updated_at = datetime(2025, 1, 15, 10, 1, 0, tzinfo=timezone.utc)
    started_at = datetime(2025, 1, 15, 10, 2, 0, tzinfo=timezone.utc)
    completed_at = datetime(2025, 1, 15, 10, 3, 0, tzinfo=timezone.utc)
    runner_started_at = datetime(2025, 1, 15, 10, 2, 30, tzinfo=timezone.utc)
    attempt = Attempt(
        id="attempt-1",
        attempt_num=1,
        builder_prompt="build this",
        auto_verify_results=[{"id": "output_exists", "passed": True}],
        agent_output="line one\nline two",
        action_log={"session_id": "session-1", "entries": []},
        token_usage_by_model=[usage],
    )
    run = Run(
        id="run-1",
        execution_mode="legacy",
        routine_id="routine-1",
        repo_name="repo-1",
        parent_run_id="parent-run",
        parent_task_id="parent-task",
        transition_tracker=TransitionTracker(counts={"S-02->S-01": 2}),
        created_at=created_at,
        updated_at=updated_at,
        started_at=started_at,
        completed_at=completed_at,
        agent_runner_started_at=runner_started_at,
        total_tokens_read=100,
        total_tokens_write=50,
        total_tokens_cache=10,
        total_duration_ms=1500,
        total_num_actions=5,
        token_usage_by_model=[run_usage],
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                title="Step 1",
                tasks=[
                    TaskState(
                        id="task-1",
                        config_id="T-01",
                        title="Task 1",
                        has_verification=False,
                        attempts=[attempt],
                    )
                ],
            )
        ],
    )

    command = build_create_run_command(run, project_path="/tmp/project")

    assert command.created_at == created_at.isoformat()
    assert command.updated_at == updated_at.isoformat()
    assert command.started_at == started_at.isoformat()
    assert command.completed_at == completed_at.isoformat()
    assert command.agent_runner_started_at == runner_started_at.isoformat()
    assert command.total_duration_ms == 1500
    assert command.total_num_actions == 5
    assert command.token_usage_by_model == [run_usage.model_dump(mode="json")]
    assert command.aggregate_metrics_are_authoritative is True
    assert command.parent_run_id == "parent-run"
    assert command.parent_task_id == "parent-task"
    assert command.transition_tracker == {"counts": {"S-02->S-01": 2}}
    assert command.initial_tasks[0].has_verification is False
    initial_attempt = command.initial_tasks[0].attempts[0]
    assert initial_attempt.builder_prompt == "build this"
    assert initial_attempt.auto_verify_results == [{"id": "output_exists", "passed": True}]
    assert initial_attempt.agent_output == "line one\nline two"
    assert attempt.action_log is not None
    assert initial_attempt.action_log == attempt.action_log.model_dump(mode="json")
    assert initial_attempt.token_usage_by_model == [usage.model_dump(mode="json")]


async def test_create_child_run_emits_event_and_projects_parent_links(
    harness: CommandHarness,
) -> None:
    await _run_handler(
        harness,
        handle_create_run,
        CreateRunCommand(
            run_id="child-run",
            routine_id="routine-child",
            project_path="/tmp/child",
            repo_name="repo-child",
            parent_run_id="parent-run",
            parent_task_id="parent-task",
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_created",
        {
            "run_id": "child-run",
            "parent_run_id": "parent-run",
            "parent_task_id": "parent-task",
        },
    )
    run = await _get_run(harness.session, "child-run")
    assert run.parent_run_id == "parent-run"
    assert run.parent_task_id == "parent-task"


async def test_delete_run_emits_tombstone_and_projects_delete(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_delete_run,
        DeleteRunCommand(
            run_id="run-1",
            deleted_by="user@example.com",
            reason="cleanup",
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_deleted",
        {
            "run_id": "run-1",
            "deleted_by": "user@example.com",
            "reason": "cleanup",
        },
    )
    result = await harness.session.execute(select(RunModel).where(RunModel.id == "run-1"))
    assert result.scalar_one_or_none() is None


async def test_start_run_action_emits_event_and_projects_status(
    harness: CommandHarness,
) -> None:
    await _create_run(harness, execution_mode="legacy")

    await _run_handler(
        harness,
        handle_legacy_run_action,
        ApplyLegacyRunAction(
            run_id="run-1",
            action=LegacyRunAction.START,
            timestamp=NOW,
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_status_changed",
        {"old_status": "draft", "new_status": "active"},
    )
    run = await _get_run(harness.session)
    assert run.status == "active"
    assert run.started_at == NOW.replace(tzinfo=None)


async def test_start_run_action_rejects_graph_run_at_command_boundary(
    harness: CommandHarness,
) -> None:
    from orchestrator.workflow import InvalidTransitionError

    await _create_run(harness)
    with pytest.raises(InvalidTransitionError):
        await _run_handler(
            harness,
            handle_legacy_run_action,
            ApplyLegacyRunAction(
                run_id="run-1",
                action=LegacyRunAction.START,
                timestamp=NOW,
            ),
        )
    run = await _get_run(harness.session)
    assert run.status == "draft"


async def test_update_run_worktree_emits_event_and_projects_metadata(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_update_run_worktree,
        UpdateRunWorktreeCommand(
            run_id="run-1",
            worktree_path="/tmp/worktrees/run-1",
            source_branch_sha="abc123",
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_worktree_updated",
        {
            "run_id": "run-1",
            "worktree_path": "/tmp/worktrees/run-1",
            "source_branch_sha": "abc123",
        },
    )
    run = await _get_run(harness.session)
    assert run.worktree_path == "/tmp/worktrees/run-1"
    assert run.source_branch_sha == "abc123"

    await _run_handler(
        harness,
        handle_update_run_worktree,
        UpdateRunWorktreeCommand(
            run_id="run-1",
            worktree_path="/tmp/worktrees/run-1-recreated",
        ),
    )
    run = await _get_run(harness.session)
    assert run.worktree_path == "/tmp/worktrees/run-1-recreated"
    assert run.source_branch_sha == "abc123"


async def test_run_worktree_lifecycle_events_are_persisted(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_request_run_worktree_creation,
        RequestRunWorktreeCreationCommand(
            run_id="run-1",
            repo_name="repo",
            source_branch="main",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_creation_requested",
        {"repo_name": "repo", "source_branch": "main"},
    )

    await _run_handler(
        harness,
        handle_fail_run_worktree_creation,
        FailRunWorktreeCreationCommand(run_id="run-1", error="repo missing"),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_creation_failed",
        {"error": "repo missing"},
    )


async def test_run_worktree_reset_events_are_persisted(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_request_run_worktree_reset,
        RequestRunWorktreeResetCommand(
            run_id="run-1",
            worktree_path="/tmp/worktrees/run-1",
            reset_type="resume_uncommitted",
            head_before="abc123",
            reason="resume_strategy=reset_worktree",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_reset_requested",
        {
            "worktree_path": "/tmp/worktrees/run-1",
            "reset_type": "resume_uncommitted",
            "head_before": "abc123",
        },
    )

    await _run_handler(
        harness,
        handle_complete_run_worktree_reset,
        CompleteRunWorktreeResetCommand(
            run_id="run-1",
            worktree_path="/tmp/worktrees/run-1",
            reset_type="resume_uncommitted",
            head_before="abc123",
            head_after="abc123",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_reset_completed",
        {"reset_type": "resume_uncommitted", "head_after": "abc123"},
    )

    await _run_handler(
        harness,
        handle_fail_run_worktree_reset,
        FailRunWorktreeResetCommand(
            run_id="run-1",
            worktree_path="/tmp/worktrees/run-1",
            reset_type="checkout_ref",
            error="bad ref",
            target_ref="missing",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_reset_failed",
        {"reset_type": "checkout_ref", "error": "bad ref", "target_ref": "missing"},
    )


async def test_run_worktree_commit_events_are_persisted(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_request_run_worktree_commit,
        RequestRunWorktreeCommitCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id="attempt-1",
            worktree_path="/tmp/worktrees/run-1",
            commit_type="builder_submit",
            message="Auto-commit builder changes for task task-1",
            head_before="abc123",
            reason="apply_submission",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_commit_requested",
        {
            "task_id": "task-1",
            "attempt_id": "attempt-1",
            "commit_type": "builder_submit",
            "message": "Auto-commit builder changes for task task-1",
            "head_before": "abc123",
        },
    )

    await _run_handler(
        harness,
        handle_complete_run_worktree_commit,
        CompleteRunWorktreeCommitCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id="attempt-1",
            worktree_path="/tmp/worktrees/run-1",
            commit_type="builder_submit",
            message="Auto-commit builder changes for task task-1",
            created_commit=True,
            head_before="abc123",
            head_after="def456",
            commit_sha="def456",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_commit_completed",
        {"created_commit": True, "head_after": "def456", "commit_sha": "def456"},
    )

    await _run_handler(
        harness,
        handle_fail_run_worktree_commit,
        FailRunWorktreeCommitCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id="attempt-1",
            worktree_path="/tmp/worktrees/run-1",
            commit_type="builder_submit",
            message="Auto-commit builder changes for task task-1",
            error="commit failed",
        ),
    )
    await _assert_latest_event(
        harness.session,
        "run_worktree_commit_failed",
        {"commit_type": "builder_submit", "error": "commit failed"},
    )


async def test_start_fan_out_parent_rejects_ordinary_task(
    harness: CommandHarness,
) -> None:
    await _create_base_run_step_task(harness, execution_mode="legacy")
    await _run_handler(
        harness,
        handle_legacy_run_action,
        ApplyLegacyRunAction(run_id="run-1", action=LegacyRunAction.START, timestamp=NOW),
    )
    before = len(await _stored_events(harness.session))
    with pytest.raises(InvalidTransitionError):
        await handle_start_fan_out_parent(
            StartFanOutParentCommand(run_id="run-1", task_id="task-1"),
            harness.store,
            harness.session,
        )
    assert len(await _stored_events(harness.session)) == before


async def test_complete_run_accepts_owner_verified_completion(
    harness: CommandHarness,
) -> None:
    await _create_base_run_step_task(
        harness,
        task_status=TaskStatus.COMPLETED,
        execution_mode="legacy",
    )
    await _start_legacy_run(harness)
    await harness.session.execute(text("UPDATE steps SET completed = 1 WHERE id = 'step-1'"))

    await _run_handler(
        harness,
        handle_legacy_run_action,
        ApplyLegacyRunAction(
            run_id="run-1",
            action=LegacyRunAction.COMPLETE,
            timestamp=NOW,
        ),
    )

    assert (await _get_run(harness.session)).status == "completed"


async def test_historical_step_rewind_event_projects_advanced_run(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)
    await harness.session.execute(text("UPDATE runs SET current_step_index = 3 WHERE id = 'run-1'"))
    await harness.session.flush()

    await harness.store.append(
        StepIndexRewound(run_id="run-1", event_type="step_index_rewound", target_step_index=1)
    )

    await _assert_latest_event(
        harness.session,
        "step_index_rewound",
        {"run_id": "run-1", "target_step_index": 1},
    )
    run = await _get_run(harness.session)
    assert run.current_step_index == 1


async def test_historical_step_rewind_event_replays_target_index(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await harness.store.append(
        StepIndexRewound(run_id="run-1", event_type="step_index_rewound", target_step_index=2)
    )

    await _assert_latest_event(
        harness.session,
        "step_index_rewound",
        {"run_id": "run-1", "target_step_index": 2},
    )
    run = await _get_run(harness.session)
    assert run.current_step_index == 0


async def test_create_task_attempt_rejects_draft_and_cancelled_run(
    harness: CommandHarness,
) -> None:
    await _create_base_run_step_task(harness, execution_mode="legacy")
    command = CreateTaskAttemptCommand(
        run_id="run-1",
        task_id="task-1",
        attempt_id="attempt-1",
        attempt_num=1,
        started_at=NOW,
    )
    before = len(await _stored_events(harness.session))
    with pytest.raises(InvalidTransitionError, match="run is draft"):
        await handle_create_task_attempt(command, harness.store, harness.session)
    assert len(await _stored_events(harness.session)) == before

    await _start_legacy_run(harness)
    await _run_handler(
        harness,
        handle_legacy_run_action,
        ApplyLegacyRunAction(
            run_id="run-1",
            action=LegacyRunAction.CANCEL,
            physical_stop_complete=True,
            timestamp=NOW,
        ),
    )
    before = len(await _stored_events(harness.session))
    with pytest.raises(InvalidTransitionError, match="run is cancelled"):
        await handle_create_task_attempt(command, harness.store, harness.session)
    assert len(await _stored_events(harness.session)) == before


def test_create_task_attempt_rejects_caller_selected_task_status() -> None:
    with pytest.raises(ValidationError):
        CreateTaskAttemptCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id="attempt-1",
            attempt_num=1,
            started_at=NOW,
            new_task_status=TaskStatus.FAILED,
        )


def test_attempt_telemetry_rejects_caller_selected_task_status() -> None:
    with pytest.raises(ValidationError):
        UpdateLatestAttemptCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id="attempt-1",
            new_task_status=TaskStatus.FAILED,
        )


async def test_update_run_metadata_merges_runner_config(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_update_run_metadata,
        UpdateRunMetadataCommand(
            run_id="run-1",
            runner_config_delta={"pid": 1234, "container_id": "abc"},
        ),
    )

    await _assert_latest_event(
        harness.session,
        "run_metadata_updated",
        {
            "runner_config_delta": {"pid": 1234, "container_id": "abc"},
        },
    )
    run = await _get_run(harness.session)
    assert run.runner_config == {"pid": 1234, "container_id": "abc"}


def test_task_revert_command_rejects_caller_snapshot_status() -> None:
    with pytest.raises(ValidationError):
        RecordTaskRevertedCommand(
            run_id="run-1",
            task_id="task-1",
            new_attempt_id="attempt-2",
            reverted_at=NOW,
            reverted_from_status=TaskStatus.VERIFYING,
            task_snapshot={"id": "task-1", "status": "completed"},
        )


async def test_update_parent_oversight_facts_emits_event_and_projects_merged_state(
    harness: CommandHarness,
) -> None:
    await _create_run(harness)

    await _run_handler(
        harness,
        handle_update_parent_oversight_facts,
        UpdateParentOversightFactsCommand(
            run_id="run-1",
            patch={
                "coordination_warnings": ["missing child evidence"],
                "delegated_work": {"task-1": {"status": "active"}},
            },
        ),
    )
    await _run_handler(
        harness,
        handle_update_parent_oversight_facts,
        UpdateParentOversightFactsCommand(
            run_id="run-1",
            patch={
                "coordination_warnings": ["missing child evidence"],
                "delegated_work": {"task-2": {"status": "pending"}},
            },
        ),
    )

    await _assert_latest_event(
        harness.session,
        "parent_oversight_facts_updated",
        {"run_id": "run-1"},
    )
    run = await _get_run(harness.session)
    assert run.oversight_state["coordination_warnings"] == ["missing child evidence"]
    assert run.oversight_state["delegated_work"] == {
        "task-1": {"status": "active"},
        "task-2": {"status": "pending"},
    }


def test_fan_out_children_command_rejects_caller_selected_parent_status() -> None:
    with pytest.raises(ValidationError):
        CreateFanOutChildrenCommand(
            run_id="run-1",
            step_id="step-1",
            parent_task_id="task-1",
            parent_new_status=TaskStatus.COMPLETED,
        )
