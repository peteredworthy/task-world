"""Unit tests for event-sourced command handlers using real SQLite."""

from __future__ import annotations


import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.db import SqliteEventStore, StoredEvent
from orchestrator.db import EventV2Model, RunModel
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
    CreateRunCommand,
    DeleteRunCommand,
    CompleteRunWorktreeCommitCommand,
    CompleteRunWorktreeResetCommand,
    FailRunWorktreeCreationCommand,
    FailRunWorktreeCommitCommand,
    FailRunWorktreeResetCommand,
    RequestRunWorktreeCreationCommand,
    RequestRunWorktreeCommitCommand,
    RequestRunWorktreeResetCommand,
    StepIndexRewound,
    UpdateRunWorktreeCommand,
    build_create_run_command,
    handle_create_run,
    handle_delete_run,
    handle_complete_run_worktree_commit,
    handle_complete_run_worktree_reset,
    handle_fail_run_worktree_creation,
    handle_fail_run_worktree_commit,
    handle_fail_run_worktree_reset,
    handle_request_run_worktree_creation,
    handle_request_run_worktree_commit,
    handle_request_run_worktree_reset,
    handle_update_run_worktree,
)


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


async def _get_run(session: AsyncSession, run_id: str = "run-1") -> RunModel:
    result = await session.execute(select(RunModel).where(RunModel.id == run_id))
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
