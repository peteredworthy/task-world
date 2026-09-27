"""Integration tests for auto-verify wired into the workflow service.

Tests use a real SQLite in-memory database, real subprocess execution via
LocalAutoVerifyRunner, and real temporary directories. No mocking.
"""

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import (
    AgentRunnerType,
    ChecklistStatus,
    Priority,
    RoutineSource,
    RunStatus,
    TaskStatus,
)
from orchestrator.db import (
    RunModel,
    SqliteEventStore,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.state.models import Attempt, ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow import InvalidTransitionError, LocalAutoVerifyRunner

from orchestrator.workflow.service import (
    WorkflowService,
    find_task_config,
    resolve_auto_verify_config,
)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


def _embedded_routine_with_auto_verify(
    auto_verify_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a routine_embedded dict with auto_verify config on the task."""
    return {
        "id": "av-routine",
        "name": "Auto-Verify Test Routine",
        "steps": [
            {
                "id": "S-01",
                "title": "Step 1",
                "tasks": [
                    {
                        "id": "T-01",
                        "title": "Task with auto-verify",
                        "task_context": "Do the thing",
                        "requirements": [{"id": "R1", "desc": "It works"}],
                        "auto_verify": {
                            "items": auto_verify_items,
                            "tail_lines": 10,
                        },
                    }
                ],
            }
        ],
    }


def _make_run_with_auto_verify(
    project_path: str,
    auto_verify_items: list[dict[str, Any]],
) -> Run:
    """Create a run with an embedded routine containing auto_verify config."""
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        execution_mode="legacy",
        id="run-av",
        repo_name="test-repo",
        worktree_path=project_path,  # Set worktree_path for auto-verify to work
        status=RunStatus.DRAFT,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        routine_id="av-routine",
        routine_source=RoutineSource.EMBEDDED,
        routine_embedded=_embedded_routine_with_auto_verify(auto_verify_items),
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[
                    TaskState(
                        id="task-1",
                        config_id="T-01",
                        status=TaskStatus.PENDING,
                        checklist=[
                            ChecklistItem(
                                req_id="R1",
                                desc="It works",
                                priority=Priority.CRITICAL,
                            )
                        ],
                        max_attempts=3,
                    )
                ],
            )
        ],
        created_at=now,
        updated_at=now,
    )


def _make_run_without_auto_verify(project_path: str) -> Run:
    """Create a run with no auto_verify config (routine_embedded with empty items)."""
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        execution_mode="legacy",
        id="run-no-av",
        repo_name="test-repo",
        worktree_path=project_path,
        status=RunStatus.DRAFT,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        routine_id="no-av-routine",
        routine_source=RoutineSource.EMBEDDED,
        routine_embedded={
            "id": "no-av-routine",
            "name": "No Auto-Verify Routine",
            "steps": [
                {
                    "id": "S-01",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Task without auto-verify",
                            "task_context": "Do the thing",
                            "requirements": [{"id": "R1", "desc": "It works"}],
                        }
                    ],
                }
            ],
        },
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[
                    TaskState(
                        id="task-1",
                        config_id="T-01",
                        status=TaskStatus.PENDING,
                        checklist=[
                            ChecklistItem(
                                req_id="R1",
                                desc="It works",
                                priority=Priority.CRITICAL,
                            )
                        ],
                        max_attempts=3,
                    )
                ],
            )
        ],
        created_at=now,
        updated_at=now,
    )


# --- Pure function tests ---


class TestFindTaskConfig:
    def test_finds_existing_task(self) -> None:
        from orchestrator.config.models import RoutineConfig

        routine = RoutineConfig.model_validate(
            _embedded_routine_with_auto_verify([{"id": "check1", "cmd": "echo ok", "must": True}])
        )
        task_config = find_task_config(routine, "T-01")
        assert task_config is not None
        assert task_config.id == "T-01"
        assert len(task_config.auto_verify.items) == 1

    def test_returns_none_for_missing_task(self) -> None:
        from orchestrator.config.models import RoutineConfig

        routine = RoutineConfig.model_validate(_embedded_routine_with_auto_verify([]))
        assert find_task_config(routine, "nonexistent") is None

    def test_finds_correct_task_when_ids_reused_across_steps(self) -> None:
        from orchestrator.config.models import RoutineConfig

        # Create routine with two steps, each with a task "T-01" but different configs
        routine_dict = {
            "id": "multi-step-routine",
            "name": "Multi-Step Test Routine",
            "steps": [
                {
                    "id": "S-01",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Task in Step 1",
                            "task_context": "Do step 1 thing",
                            "requirements": [{"id": "R1", "desc": "Step 1 requirement"}],
                            "auto_verify": {
                                "items": [{"id": "check-s1", "cmd": "echo step1", "must": True}],
                                "tail_lines": 10,
                            },
                        }
                    ],
                },
                {
                    "id": "S-02",
                    "title": "Step 2",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Task in Step 2",
                            "task_context": "Do step 2 thing",
                            "requirements": [{"id": "R1", "desc": "Step 2 requirement"}],
                            "auto_verify": {
                                "items": [{"id": "check-s2", "cmd": "echo step2", "must": True}],
                                "tail_lines": 10,
                            },
                        }
                    ],
                },
            ],
        }
        routine = RoutineConfig.model_validate(routine_dict)

        # Find with step_config_id="S-01"
        task_s1 = find_task_config(routine, "T-01", step_config_id="S-01")
        assert task_s1 is not None
        assert task_s1.id == "T-01"
        assert task_s1.title == "Task in Step 1"
        assert len(task_s1.auto_verify.items) == 1
        assert task_s1.auto_verify.items[0].id == "check-s1"

        # Find with step_config_id="S-02"
        task_s2 = find_task_config(routine, "T-01", step_config_id="S-02")
        assert task_s2 is not None
        assert task_s2.id == "T-01"
        assert task_s2.title == "Task in Step 2"
        assert len(task_s2.auto_verify.items) == 1
        assert task_s2.auto_verify.items[0].id == "check-s2"

        # Verify they are different configs
        assert task_s1.title != task_s2.title
        assert task_s1.auto_verify.items[0].id != task_s2.auto_verify.items[0].id

        # Without step_config_id, returns first match (S-01)
        task_first = find_task_config(routine, "T-01")
        assert task_first is not None
        assert task_first.title == "Task in Step 1"


class TestResolveAutoVerifyConfig:
    def test_returns_config_when_items_present(self) -> None:
        run = _make_run_with_auto_verify("/tmp", [{"id": "check1", "cmd": "echo ok", "must": True}])
        config = resolve_auto_verify_config(run, "T-01")
        assert config is not None
        assert len(config.items) == 1
        assert config.items[0].id == "check1"

    def test_returns_none_when_no_items(self) -> None:
        run = _make_run_with_auto_verify("/tmp", [])
        config = resolve_auto_verify_config(run, "T-01")
        assert config is None

    def test_returns_none_when_no_routine_embedded(self) -> None:
        now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
        run = Run(
            execution_mode="legacy",
            id="run-1",
            repo_name="/tmp",
            status=RunStatus.DRAFT,
            routine_id="some-routine",
            routine_embedded=None,
            steps=[],
            created_at=now,
            updated_at=now,
        )
        config = resolve_auto_verify_config(run, "T-01")
        assert config is None

    def test_returns_none_when_task_not_found(self) -> None:
        run = _make_run_with_auto_verify("/tmp", [{"id": "check1", "cmd": "echo ok"}])
        config = resolve_auto_verify_config(run, "nonexistent-task")
        assert config is None

    def test_resolves_correct_config_with_duplicate_task_ids(self) -> None:
        # Create Run with routine_embedded having two steps with "T-01" but different auto_verify
        now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
        run = Run(
            execution_mode="legacy",
            id="run-multi-step",
            repo_name="test-repo",
            worktree_path="/tmp",
            status=RunStatus.DRAFT,
            routine_id="multi-step-routine",
            routine_source=RoutineSource.EMBEDDED,
            routine_embedded={
                "id": "multi-step-routine",
                "name": "Multi-Step Test Routine",
                "steps": [
                    {
                        "id": "S-01",
                        "title": "Step 1",
                        "tasks": [
                            {
                                "id": "T-01",
                                "title": "Task in Step 1",
                                "task_context": "Do step 1 thing",
                                "requirements": [{"id": "R1", "desc": "Step 1 requirement"}],
                                "auto_verify": {
                                    "items": [
                                        {"id": "check-s1", "cmd": "echo step1", "must": True}
                                    ],
                                    "tail_lines": 10,
                                },
                            }
                        ],
                    },
                    {
                        "id": "S-02",
                        "title": "Step 2",
                        "tasks": [
                            {
                                "id": "T-01",
                                "title": "Task in Step 2",
                                "task_context": "Do step 2 thing",
                                "requirements": [{"id": "R1", "desc": "Step 2 requirement"}],
                                "auto_verify": {
                                    "items": [
                                        {"id": "check-s2", "cmd": "echo step2", "must": True}
                                    ],
                                    "tail_lines": 10,
                                },
                            }
                        ],
                    },
                ],
            },
            steps=[],
            created_at=now,
            updated_at=now,
        )

        # Resolve with step_config_id="S-01"
        config_s1 = resolve_auto_verify_config(run, "T-01", step_config_id="S-01")
        assert config_s1 is not None
        assert len(config_s1.items) == 1
        assert config_s1.items[0].id == "check-s1"

        # Resolve with step_config_id="S-02"
        config_s2 = resolve_auto_verify_config(run, "T-01", step_config_id="S-02")
        assert config_s2 is not None
        assert len(config_s2.items) == 1
        assert config_s2.items[0].id == "check-s2"


# --- Integration tests with real DB and subprocess ---


async def test_submit_rejects_no_attempt_states_before_auto_verify(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Direct submission asks the owner before indexing or running a check."""
    service = WorkflowService(session, auto_verify_runner=LocalAutoVerifyRunner())
    for suffix, status in (("pending", TaskStatus.PENDING), ("building", TaskStatus.BUILDING)):
        marker = tmp_path / f"submit-{suffix}-ran"
        run = _make_run_with_auto_verify(
            str(tmp_path),
            [{"id": "must-not-run", "cmd": f"touch {marker}", "must": True}],
        )
        run.id = f"run-submit-{suffix}"
        run.steps[0].id = f"step-submit-{suffix}"
        run.steps[0].tasks[0].id = f"task-submit-{suffix}"
        run.status = RunStatus.ACTIVE
        run.steps[0].tasks[0].status = status
        await service.create_run(run)
        await service.apply_start_run(run.id)

        with pytest.raises(InvalidTransitionError, match="Cannot verify"):
            await service.submit_for_verification(run.id, run.steps[0].tasks[0].id)
        await session.rollback()
        assert not marker.exists()


async def test_check_submission_rejects_no_attempt_states_before_auto_verify(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Split readiness checking asks the owner before indexing or running a check."""
    service = WorkflowService(session, auto_verify_runner=LocalAutoVerifyRunner())
    for suffix, status in (("pending", TaskStatus.PENDING), ("building", TaskStatus.BUILDING)):
        marker = tmp_path / f"check-{suffix}-ran"
        run = _make_run_with_auto_verify(
            str(tmp_path),
            [{"id": "must-not-run", "cmd": f"touch {marker}", "must": True}],
        )
        run.id = f"run-check-{suffix}"
        run.steps[0].id = f"step-check-{suffix}"
        run.steps[0].tasks[0].id = f"task-check-{suffix}"
        run.status = RunStatus.ACTIVE
        run.steps[0].tasks[0].status = status
        await service.create_run(run)
        await service.apply_start_run(run.id)

        with pytest.raises(InvalidTransitionError, match="Cannot verify"):
            await service.check_submission(run.id, run.steps[0].tasks[0].id)
        await session.rollback()
        assert not marker.exists()


async def test_submit_without_auto_verify_unchanged(session: AsyncSession, tmp_path: Path) -> None:
    """When no auto_verify config, submit_for_verification works as before."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_without_auto_verify(str(tmp_path))
    await service.create_run(run)
    await service.apply_start_run("run-no-av")
    await service.start_task("run-no-av", "task-1")
    await service.update_checklist_item("run-no-av", "task-1", "R1", ChecklistStatus.DONE)

    result = await service.submit_for_verification("run-no-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING

    # Verify task is in VERIFYING state
    task = await service.get_task("run-no-av", "task-1")
    assert task.status == TaskStatus.VERIFYING


async def test_submit_with_passing_auto_verify(session: AsyncSession, tmp_path: Path) -> None:
    """When auto_verify items all pass, task stays in VERIFYING."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [
            {"id": "check1", "cmd": "echo ok", "must": True},
            {"id": "check2", "cmd": "echo also_ok", "must": False},
        ],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    result = await service.submit_for_verification("run-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING

    # Verify task is in VERIFYING and results are stored
    task = await service.get_task("run-av", "task-1")
    assert task.status == TaskStatus.VERIFYING
    assert len(task.attempts) == 1
    assert len(task.attempts[0].auto_verify_results) == 2
    assert task.attempts[0].auto_verify_results[0]["passed"] is True
    assert task.attempts[0].auto_verify_results[1]["passed"] is True


async def test_submit_with_failing_must_auto_verify(session: AsyncSession, tmp_path: Path) -> None:
    """When auto_verify must-items fail before the gate, the task stays BUILDING
    with feedback — no GateBlockedError, no transition to VERIFYING."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [
            {"id": "check1", "cmd": "false", "must": True},
            {"id": "check2", "cmd": "echo ok", "must": False},
        ],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    # Pre-gate auto_verify runs first; failing must-item blocks the transition
    # and returns a result with BUILDING status (no exception).
    result = await service.submit_for_verification("run-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING
    assert result.error is not None
    assert "pre-gate" in result.error

    # Task must still be in BUILDING — no transition happened
    task = await service.get_task("run-av", "task-1")
    assert task.status == TaskStatus.BUILDING
    assert task.current_attempt == 1
    assert len(task.attempts) == 1

    # Current attempt should have auto_verify_results stored
    assert len(task.attempts[0].auto_verify_results) == 2
    assert task.attempts[0].auto_verify_results[0]["passed"] is False
    assert task.attempts[0].auto_verify_results[0]["item_id"] == "check1"
    assert task.attempts[0].verifier_comment is not None
    assert "Auto-verify failed" in task.attempts[0].verifier_comment
    assert "command `false` failed" in task.attempts[0].verifier_comment


async def test_submit_with_failing_non_must_still_verifying(
    session: AsyncSession, tmp_path: Path
) -> None:
    """When only non-must auto_verify items fail, task stays in VERIFYING."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [
            {"id": "check1", "cmd": "echo ok", "must": True},
            {"id": "check2", "cmd": "false", "must": False},
        ],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    result = await service.submit_for_verification("run-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING

    # Results should still be stored even though must items passed
    task = await service.get_task("run-av", "task-1")
    assert task.status == TaskStatus.VERIFYING
    assert len(task.attempts[0].auto_verify_results) == 2
    assert task.attempts[0].auto_verify_results[1]["passed"] is False


async def test_auto_verify_events_emitted(session: AsyncSession, tmp_path: Path) -> None:
    """Auto-verify emits an AutoVerifyCompleted event."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [{"id": "check1", "cmd": "echo ok", "must": True}],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-av", "task-1")

    # Query persisted events
    store = SqliteEventStore(session)
    events = await store.get_stream("run-av")
    event_types = [e.event_type for e in events]
    assert "auto_verify_completed" in event_types

    # Find the auto_verify event and check its payload
    av_event = next(e for e in events if e.event_type == "auto_verify_completed")
    av_payload = json.loads(av_event.payload)
    assert av_payload["passed"] is True
    assert av_payload["task_id"] == "task-1"


async def test_auto_verify_failure_events(session: AsyncSession, tmp_path: Path) -> None:
    """When pre-gate auto-verify fails, AutoVerifyCompleted event is emitted
    and the task stays in BUILDING (no GateBlockedError)."""
    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [{"id": "check1", "cmd": "false", "must": True}],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    result = await service.submit_for_verification("run-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING

    store = SqliteEventStore(session)
    events = await store.get_stream("run-av")
    event_types = [e.event_type for e in events]

    # auto_verify_completed event must be emitted even though transition was blocked
    assert "auto_verify_completed" in event_types

    # Task stays in BUILDING — no BUILDING->VERIFYING transition
    task_status_events = [e for e in events if e.event_type == "task_status_changed"]
    # Only: PENDING -> BUILDING (start_task); no further transitions
    assert len(task_status_events) == 1
    assert json.loads(task_status_events[0].payload)["new_status"] == "building"

    av_event = next(e for e in events if e.event_type == "auto_verify_completed")
    av_payload = json.loads(av_event.payload)
    assert av_payload["passed"] is False
    assert av_payload["failing_must_items"] == ["check1"]


async def test_no_runner_skips_auto_verify(session: AsyncSession, tmp_path: Path) -> None:
    """When no auto_verify_runner is set, auto-verify is skipped even with config."""
    # Create service WITHOUT a runner
    service = WorkflowService(session)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [{"id": "check1", "cmd": "false", "must": True}],
    )
    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    # Even though the command would fail, it should not run since no runner
    result = await service.submit_for_verification("run-av", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING


async def test_auto_verify_revision_then_pass(session: AsyncSession, tmp_path: Path) -> None:
    """Full cycle: pre-gate auto-verify blocks, fix, auto-verify passes, complete."""
    from orchestrator.config import AgentRunnerType

    # Create a script that fails the first time and passes the second
    script = tmp_path / "check.sh"
    script.write_text(
        "#!/bin/bash\n"
        "COUNT=$(cat attempt_count 2>/dev/null || echo 0)\n"
        "echo $((COUNT + 1)) > attempt_count\n"
        'if [ "$COUNT" -ge "1" ]; then exit 0; else exit 1; fi\n'
    )
    script.chmod(0o755)

    runner = LocalAutoVerifyRunner()
    service = WorkflowService(session, auto_verify_runner=runner)

    run = _make_run_with_auto_verify(
        str(tmp_path),
        [{"id": "check1", "cmd": f"bash {script}", "must": True}],
    )
    # Set agent runner config
    run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
    run.agent_runner_config = {
        "model": "claude-sonnet-4-5-20250514",
        "temperature": 0.7,
        "api_key": "secret-key",
    }

    await service.create_run(run)
    await service.apply_start_run("run-av")
    await service.start_task("run-av", "task-1")
    await service.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)

    # First submit: pre-gate auto-verify fails -> task stays BUILDING with feedback
    result1 = await service.submit_for_verification("run-av", "task-1")
    assert result1.success is True
    assert result1.new_status == TaskStatus.BUILDING
    assert "pre-gate" in result1.error

    # Task is still BUILDING, same attempt
    task_mid = await service.get_task("run-av", "task-1")
    assert task_mid.status == TaskStatus.BUILDING
    assert task_mid.current_attempt == 1

    # Second submit: script passes now (COUNT=1 -> exit 0)
    result2 = await service.submit_for_verification("run-av", "task-1")
    assert result2.new_status == TaskStatus.VERIFYING
    assert result2.success is True

    # Complete verification
    await service.set_grade("run-av", "task-1", "R1", "A")
    result3 = await service.complete_verification("run-av", "task-1")
    assert result3.new_status == TaskStatus.COMPLETED

    # Verify final state — single attempt (no revision was created)
    task = await service.get_task("run-av", "task-1")
    assert task.status == TaskStatus.COMPLETED
    assert task.current_attempt == 1
    assert len(task.attempts) == 1
    # The attempt's auto_verify_results hold the post-gate (passing) run
    assert task.attempts[0].auto_verify_results[0]["passed"] is True

    # Verify agent snapshot was populated on the single attempt
    assert task.attempts[0].agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert task.attempts[0].agent_model == "claude-sonnet-4-5-20250514"
    assert task.attempts[0].agent_settings["model"] == "claude-sonnet-4-5-20250514"
    assert task.attempts[0].agent_settings["temperature"] == 0.7
    assert "api_key" not in task.attempts[0].agent_settings


async def test_auto_verify_results_persist_across_sessions(
    tmp_path: Path,
) -> None:
    """Auto-verify results survive across separate database sessions."""
    db_path = tmp_path / "test_av.db"

    # Session 1: Create and run auto-verify
    engine1 = create_engine(str(db_path))
    await init_db(engine1)
    factory1 = create_session_factory(engine1)

    async with factory1() as session1:
        runner = LocalAutoVerifyRunner()
        service1 = WorkflowService(session1, auto_verify_runner=runner)

        run = _make_run_with_auto_verify(
            str(tmp_path),
            [{"id": "check1", "cmd": "echo hello", "must": True}],
        )
        await service1.create_run(run)
        await service1.apply_start_run("run-av")
        await service1.start_task("run-av", "task-1")
        await service1.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)
        await service1.submit_for_verification("run-av", "task-1")

    await engine1.dispose()

    # Session 2: Verify results survived
    engine2 = create_engine(str(db_path))
    factory2 = create_session_factory(engine2)

    async with factory2() as session2:
        service2 = WorkflowService(session2)
        task = await service2.get_task("run-av", "task-1")
        assert task.status == TaskStatus.VERIFYING
        assert len(task.attempts[0].auto_verify_results) == 1
        assert task.attempts[0].auto_verify_results[0]["passed"] is True
        assert "hello" in task.attempts[0].auto_verify_results[0]["output"]

    await engine2.dispose()


@pytest.mark.asyncio
async def test_failed_submission_auto_verify_cannot_overwrite_recovered_attempt(
    tmp_path: Path,
) -> None:
    """A failed check from attempt one cannot write into recovered attempt two."""
    engine = create_engine(str(tmp_path / "submission-replacement.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    entered = tmp_path / "submission-entered"
    release = tmp_path / "submission-release"
    command = f"touch {entered}; while [ ! -f {release} ]; do sleep 0.02; done; exit 1"

    async with factory() as setup_session:
        service = WorkflowService(setup_session, auto_verify_runner=LocalAutoVerifyRunner())
        run = _make_run_with_auto_verify(
            str(tmp_path),
            [{"id": "blocking-check", "cmd": command, "must": True}],
        )
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.start_task(run.id, "task-1")
        await service.update_checklist_item(run.id, "task-1", "R1", ChecklistStatus.DONE)

    async with factory() as submission_session, factory() as replacement_session:
        submission = asyncio.create_task(
            WorkflowService(
                submission_session,
                auto_verify_runner=LocalAutoVerifyRunner(),
            ).submit_for_verification("run-av", "task-1")
        )
        for _ in range(100):
            if entered.exists():
                break
            await asyncio.sleep(0.01)
        assert entered.exists(), "attempt-one check did not reach its real subprocess barrier"

        replacement = WorkflowService(replacement_session)
        await replacement.apply_stop_run("run-av")
        await replacement.apply_pause_run("run-av", reason="replace submission attempt")
        await replacement.recover_run("run-av", "task-1", reset_branch=False)
        await replacement.apply_resume_run("run-av")
        release.touch()

        with pytest.raises(InvalidTransitionError, match="stale auto-verification"):
            await asyncio.wait_for(submission, timeout=5)
        current = await replacement.get_task("run-av", "task-1")

    assert current.current_attempt == 2
    assert current.status == TaskStatus.BUILDING
    assert len(current.attempts) == 2
    assert current.attempts[-1].auto_verify_results == []
    assert current.attempts[-1].verifier_comment is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_checked_submission_auto_verify_cannot_approve_recovered_attempt(
    tmp_path: Path,
) -> None:
    """A passing readiness check cannot authorize a replacement attempt."""
    engine = create_engine(str(tmp_path / "checked-submission-replacement.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    entered = tmp_path / "checked-submission-entered"
    release = tmp_path / "checked-submission-release"
    command = f"touch {entered}; while [ ! -f {release} ]; do sleep 0.02; done"

    async with factory() as setup_session:
        service = WorkflowService(setup_session, auto_verify_runner=LocalAutoVerifyRunner())
        run = _make_run_with_auto_verify(
            str(tmp_path),
            [{"id": "blocking-check", "cmd": command, "must": True}],
        )
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.start_task(run.id, "task-1")
        await service.update_checklist_item(run.id, "task-1", "R1", ChecklistStatus.DONE)

    async with factory() as check_session, factory() as replacement_session:
        checking = asyncio.create_task(
            WorkflowService(
                check_session,
                auto_verify_runner=LocalAutoVerifyRunner(),
            ).check_submission("run-av", "task-1")
        )
        for _ in range(100):
            if entered.exists():
                break
            await asyncio.sleep(0.01)
        assert entered.exists(), "attempt-one readiness check did not reach its subprocess barrier"

        replacement = WorkflowService(replacement_session)
        await replacement.apply_stop_run("run-av")
        await replacement.apply_pause_run("run-av", reason="replace checked submission")
        await replacement.recover_run("run-av", "task-1", reset_branch=False)
        await replacement.apply_resume_run("run-av")
        replacement_before_release = await replacement.get_task("run-av", "task-1")
        release.touch()

        with pytest.raises(InvalidTransitionError, match="stale auto-verification"):
            await asyncio.wait_for(checking, timeout=5)
        current = await replacement.get_task("run-av", "task-1")

    assert current.current_attempt == 2
    assert current.status == TaskStatus.BUILDING
    assert current.checklist == replacement_before_release.checklist
    assert current.attempts[-1].auto_verify_results == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_step_auto_verify_subprocess_does_not_hold_sqlite_writer(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "auto-verify.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    entered = tmp_path / "verify-entered"
    release = tmp_path / "verify-release"
    command = f"touch {entered}; while [ ! -f {release} ]; do sleep 0.02; done"

    async with factory() as setup_session:
        service = WorkflowService(setup_session, auto_verify_runner=LocalAutoVerifyRunner())
        run = _make_run_with_auto_verify(str(tmp_path), [])
        assert run.routine_embedded is not None
        run.routine_embedded["steps"][0]["step_auto_verify"] = [
            {"id": "step-check", "cmd": command, "must": True}
        ]
        await service.create_run(run)
        other = _make_run_without_auto_verify(str(tmp_path))
        other.id = "run-unrelated"
        await service.create_run(other)
        await service.apply_start_run(run.id)
        await service.start_task(run.id, "task-1")
        await service.update_checklist_item(run.id, "task-1", "R1", ChecklistStatus.DONE)
        await service.submit_for_verification(run.id, "task-1")
        await service.set_grade(run.id, "task-1", "R1", "A")

    async with factory() as verify_session, factory() as unrelated_session:
        completing = asyncio.create_task(
            WorkflowService(
                verify_session,
                auto_verify_runner=LocalAutoVerifyRunner(),
            ).complete_verification("run-av", "task-1")
        )
        for _ in range(100):
            if entered.exists():
                break
            await asyncio.sleep(0.01)
        assert entered.exists(), "real auto-verify subprocess did not reach its barrier"

        try:
            await asyncio.wait_for(
                unrelated_session.execute(
                    update(RunModel)
                    .where(RunModel.id == "run-unrelated")
                    .values(last_error="harmless concurrent write")
                ),
                timeout=1,
            )
            await unrelated_session.commit()
        finally:
            release.touch()
        result = await asyncio.wait_for(completing, timeout=5)

    assert result.success is True
    assert result.new_status == TaskStatus.COMPLETED
    await engine.dispose()


@pytest.mark.asyncio
async def test_step_auto_verify_result_cannot_complete_replacement_attempt(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "replacement.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    entered = tmp_path / "replacement-entered"
    release = tmp_path / "replacement-release"
    command = f"touch {entered}; while [ ! -f {release} ]; do sleep 0.02; done"

    async with factory() as setup_session:
        service = WorkflowService(setup_session, auto_verify_runner=LocalAutoVerifyRunner())
        run = _make_run_with_auto_verify(str(tmp_path), [])
        assert run.routine_embedded is not None
        run.routine_embedded["steps"][0]["step_auto_verify"] = [
            {"id": "step-check", "cmd": command, "must": True}
        ]
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.start_task(run.id, "task-1")
        (tmp_path / "work.txt").write_text("attempt-one\n")
        await service.update_checklist_item(run.id, "task-1", "R1", ChecklistStatus.DONE)
        await service.submit_for_verification(run.id, "task-1")
        await service.set_grade(run.id, "task-1", "R1", "A")

    async with factory() as verify_session, factory() as replacement_session:
        completing = asyncio.create_task(
            WorkflowService(
                verify_session,
                auto_verify_runner=LocalAutoVerifyRunner(),
            ).complete_verification("run-av", "task-1")
        )
        for _ in range(100):
            if entered.exists():
                break
            await asyncio.sleep(0.01)
        assert entered.exists(), "attempt-one verifier did not reach its barrier"

        replacement = WorkflowService(replacement_session)
        try:
            await replacement.apply_stop_run("run-av")
            await replacement.apply_pause_run("run-av", reason="replace attempt")
            await replacement.recover_run("run-av", "task-1", reset_branch=False)
            await replacement.apply_resume_run("run-av")
            (tmp_path / "work.txt").write_text("attempt-two\n")
            await replacement.update_checklist_item("run-av", "task-1", "R1", ChecklistStatus.DONE)
            await replacement.submit_for_verification("run-av", "task-1")
            await replacement.set_grade("run-av", "task-1", "R1", "A")
        finally:
            release.touch()

        with pytest.raises(InvalidTransitionError, match="stale verification"):
            await asyncio.wait_for(completing, timeout=5)
        replacement_task = await replacement.get_task("run-av", "task-1")

    assert replacement_task.current_attempt == 2
    assert replacement_task.status == TaskStatus.VERIFYING
    assert (tmp_path / "work.txt").read_text() == "attempt-two\n"
    await engine.dispose()


@pytest.mark.asyncio
async def test_step_auto_verify_rejects_downstream_task_reset_by_recovery(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "downstream-recovery.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    entered = tmp_path / "downstream-entered"
    release = tmp_path / "downstream-release"
    command = f"touch {entered}; while [ ! -f {release} ]; do sleep 0.02; done"

    async with factory() as setup_session:
        service = WorkflowService(setup_session, auto_verify_runner=LocalAutoVerifyRunner())
        run = _make_run_with_auto_verify(str(tmp_path), [])
        assert run.routine_embedded is not None
        step_config = run.routine_embedded["steps"][0]
        step_config["step_auto_verify"] = [{"id": "step-check", "cmd": command, "must": True}]
        step_config["tasks"].append(
            {
                "id": "T-02",
                "title": "Downstream task",
                "task_context": "Finish downstream work",
                "requirements": [{"id": "R2", "desc": "Downstream works"}],
            }
        )
        first = run.steps[0].tasks[0]
        first.status = TaskStatus.COMPLETED
        first.current_attempt = 1
        first.attempts = [Attempt(id="attempt-one", attempt_num=1, outcome="passed")]
        first.checklist[0].status = ChecklistStatus.DONE
        first.checklist[0].grade = "A"
        run.steps[0].tasks.append(
            TaskState(
                id="task-2",
                config_id="T-02",
                status=TaskStatus.VERIFYING,
                current_attempt=1,
                attempts=[Attempt(id="attempt-two", attempt_num=1)],
                checklist=[
                    ChecklistItem(
                        req_id="R2",
                        desc="Downstream works",
                        priority=Priority.CRITICAL,
                        status=ChecklistStatus.DONE,
                        grade="A",
                    )
                ],
            )
        )
        await service.create_run(run)
        await service.apply_start_run(run.id)

    async with factory() as verify_session, factory() as recovery_session:
        completing = asyncio.create_task(
            WorkflowService(
                verify_session,
                auto_verify_runner=LocalAutoVerifyRunner(),
            ).complete_verification("run-av", "task-2")
        )
        for _ in range(100):
            if entered.exists():
                break
            await asyncio.sleep(0.01)
        assert entered.exists(), "downstream verifier did not reach its barrier"

        recovery = WorkflowService(recovery_session)
        try:
            await recovery.apply_stop_run("run-av")
            await recovery.apply_pause_run("run-av", reason="recover upstream")
            await recovery.recover_run("run-av", "task-1", reset_branch=False)
        finally:
            release.touch()

        with pytest.raises(InvalidTransitionError, match="stale verification"):
            await asyncio.wait_for(completing, timeout=5)
        reset_task = await recovery.get_task("run-av", "task-2")

    assert reset_task.status == TaskStatus.PENDING
    assert reset_task.attempts == []
    await engine.dispose()
