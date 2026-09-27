"""Integration tests for WorkflowService."""

import asyncio
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from collections.abc import AsyncGenerator, Awaitable, Callable

from sqlalchemy import event as sqlalchemy_event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from orchestrator.config import (
    AgentRunnerType,
    ChecklistStatus,
    Priority,
    RoutineSource,
    RunStatus,
    TaskStatus,
    load_routine_from_path,
)
from orchestrator.artifacts import (
    ArtifactGarbageCollectionConfigurationError,
    ArtifactGarbageCollectionError,
    ArtifactGarbageCollector,
    ArtifactNotFoundError,
    FilesystemArtifactStore,
    StoredArtifactRef,
)
from orchestrator.graph import Actor, ActorKind, EventEnvelope
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.db import (
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.db import (
    ProjectionRegistry,
    RunStateProjector,
    SqliteEventStore,
    TaskStateProjector,
)
from orchestrator.state.errors import (
    ChecklistItemNotFoundError,
    RunNotFoundError,
    TaskNotFoundError,
)
from orchestrator.state.factory import create_run_from_routine
from orchestrator.state.models import ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow.service import WorkflowService
from orchestrator.workflow.worktree_mutations import WorktreeMutationCoordinator
from orchestrator.workflow import (
    GateBlockedError,
    InvalidTransitionError,
    RunStatusChanged,
    TaskAction,
    TaskDecisionContext,
    TransitionResult,
    UpdateLatestAttemptCommand,
    deserialize_event,
    decide_task_transition,
    handle_update_latest_attempt,
)
from tests.unit.graph_test_utils import canonical_event_payload

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def service(session: AsyncSession, tmp_path: Path) -> WorkflowService:
    return WorkflowService(session, artifact_gc=ArtifactGarbageCollector(tmp_path / "artifacts"))


def _make_simple_run() -> Run:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        execution_mode="legacy",
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.DRAFT,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        routine_id="simple-routine",
        routine_source=RoutineSource.LOCAL,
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
                                desc="Complete the task",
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


def _embedded_simple_routine() -> dict[str, object]:
    return {
        "id": "simple-routine",
        "name": "Simple Routine",
        "steps": [
            {
                "id": "S-01",
                "title": "Only Step",
                "tasks": [
                    {
                        "id": "T-01",
                        "title": "Only Task",
                        "task_context": "Do something simple",
                        "requirements": [
                            {
                                "id": "R1",
                                "desc": "Complete the task",
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _check_result_payload(ref: StoredArtifactRef) -> dict[str, object]:
    return {
        "record_id": "check-1",
        "record_kind": "output",
        "record_type": "check_result",
        "producer_node_id": "check-node",
        "port": "check_result",
        "schema": "CheckResult",
        "candidate_id": "candidate-1",
        "task_region_id": "region-1",
        "attempt_number": 1,
        "value": {
            "status": "passed",
            "classification": "passed",
            "command_id": "check",
            "command_text": "true",
            "command": {"id": "check", "cmd": "true", "timeout_seconds": 1},
            "worktree_path": "/tmp/worktree",
            "base_snapshot_id": "snapshot-1",
            "execution_id": "execution-1",
            "duration_ms": 1,
            "stdout_tail": "tail",
            "stdout_ref": ref.model_dump(mode="json"),
            "stderr_tail": "",
            "stderr_ref": None,
            "stdout_truncated": True,
            "stderr_truncated": False,
            "timeout_seconds": 1,
            "environment_policy": {"cwd": "/tmp/worktree", "env": "inherited"},
        },
    }


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


async def test_full_lifecycle(service: WorkflowService) -> None:
    """Full lifecycle: create -> start run -> start task -> submit -> verify -> complete."""
    run = _make_simple_run()
    await service.create_run(run)

    # Start run
    started = await service.apply_start_run("run-1")
    assert started.status == RunStatus.ACTIVE

    # Start task
    result = await service.start_task("run-1", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING

    # Update checklist to pass gate
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)

    # Submit for verification
    result = await service.submit_for_verification("run-1", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.VERIFYING

    # Set grade
    item = await service.set_grade("run-1", "task-1", "R1", "A")
    assert item.grade == "A"

    # Complete verification
    result = await service.complete_verification("run-1", "task-1")
    assert result.success is True
    assert result.new_status == TaskStatus.COMPLETED

    duplicate = await service.complete_verification("run-1", "task-1")
    assert duplicate.success is True
    assert duplicate.no_op is True
    assert duplicate.new_status == TaskStatus.COMPLETED


async def test_complete_verification_rejects_empty_attempt_from_task_owner(
    service: WorkflowService,
) -> None:
    run = _make_simple_run()
    task = run.steps[0].tasks[0]
    task.status = TaskStatus.PENDING
    task.attempts = []
    task.current_attempt = 0
    await service.create_run(run)
    await service.apply_start_run(run.id)

    persisted = await service.get_task(run.id, task.id)
    owner = decide_task_transition(
        persisted,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(
            now=datetime(2025, 1, 15, 10, 35, tzinfo=timezone.utc),
            duplicate_delivery=True,
            preview=True,
        ),
    )

    assert not owner.accepted
    assert owner.reason is not None
    with pytest.raises(InvalidTransitionError, match=owner.reason):
        await service.complete_verification(run.id, task.id)


async def test_submission_and_verification_no_ops_match_task_owner(
    service: WorkflowService,
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run(run.id)
    await service.start_task(run.id, "task-1")
    await service.update_checklist_item(
        run.id,
        "task-1",
        "R1",
        ChecklistStatus.DONE,
    )
    await service.submit_for_verification(run.id, "task-1")

    verifying = await service.get_task(run.id, "task-1")
    decision_time = datetime(2025, 1, 15, 10, 35, tzinfo=timezone.utc)
    submit_owner = decide_task_transition(
        verifying,
        TaskAction.SUBMIT_FOR_VERIFICATION,
        TaskDecisionContext(now=decision_time, duplicate_delivery=True),
    )
    submitted_again = await service.submit_for_verification(run.id, "task-1")
    submission_preview = await service.check_submission(run.id, "task-1")
    assert submit_owner.accepted and submit_owner.no_op
    assert submitted_again == submit_owner.result
    assert submission_preview == submit_owner.result

    await service.set_grade(run.id, "task-1", "R1", "A")
    await service.complete_verification(run.id, "task-1")
    completed = await service.get_task(run.id, "task-1")
    verify_owner = decide_task_transition(
        completed,
        TaskAction.COMPLETE_VERIFICATION,
        TaskDecisionContext(
            now=decision_time,
            duplicate_delivery=True,
            preview=True,
        ),
    )
    verification_preview = await service.check_verification(run.id, "task-1")
    verified_again = await service.complete_verification(run.id, "task-1")
    assert verify_owner.accepted and verify_owner.no_op
    assert verification_preview == verify_owner.result
    assert verified_again == verify_owner.result


async def test_complete_verification_reloads_grade_after_writer_reservation(
    tmp_path: Path,
) -> None:
    """A stale A cannot authorize completion after another session commits F."""
    engine = create_engine(str(tmp_path / "grade-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    stale_loaded = asyncio.Event()
    replacement_committed = asyncio.Event()
    async with factory() as first_session, factory() as second_session:
        first = WorkflowService(first_session)
        second = WorkflowService(second_session)
        await first.create_run(_make_simple_run())
        await first.apply_start_run("run-1")
        await first.start_task("run-1", "task-1")
        await first.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
        await first.submit_for_verification("run-1", "task-1")
        await first.set_grade("run-1", "task-1", "R1", "A")

        async def complete_from_stale_identity_map() -> object:
            stale = await first.get_run("run-1")
            assert stale.steps[0].tasks[0].checklist[0].grade == "A"
            stale_loaded.set()
            await replacement_committed.wait()
            return await first.complete_verification("run-1", "task-1")

        async def replace_grade_without_changing_task_status() -> None:
            await stale_loaded.wait()
            await second.set_grade("run-1", "task-1", "R1", "F")
            replacement_committed.set()

        completing = asyncio.create_task(complete_from_stale_identity_map())
        replacing = asyncio.create_task(replace_grade_without_changing_task_status())
        result, _ = await asyncio.gather(completing, replacing)

        assert isinstance(result, TransitionResult)
        assert result.new_status == TaskStatus.BUILDING
        current = await second.get_run("run-1")
        assert current.status == RunStatus.ACTIVE
        assert current.steps[0].tasks[0].status == TaskStatus.BUILDING
        assert current.steps[0].tasks[0].checklist[0].grade == "F"
    await engine.dispose()


async def test_state_survives_restart(session: AsyncSession) -> None:
    """State persists across service instances (simulated restart)."""
    service1 = WorkflowService(session)

    run = _make_simple_run()
    await service1.create_run(run)
    await service1.apply_start_run("run-1")

    # Simulate restart by creating a new service with same session
    service2 = WorkflowService(session)
    loaded = await service2.get_run("run-1")
    assert loaded.status == RunStatus.ACTIVE
    assert loaded.started_at is not None


async def test_events_logged(service: WorkflowService, session: AsyncSession) -> None:
    """Events are persisted to the event store."""
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    store = SqliteEventStore(session)
    events = await store.get_stream("run-1")
    assert len(events) >= 2
    event_types = [e.event_type for e in events]
    assert "run_status_changed" in event_types
    assert "task_status_changed" in event_types


async def test_start_task_projects_attempt_without_save_run(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")

    result = await service.start_task("run-1", "task-1")

    assert result.success is True
    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.BUILDING
    assert task.current_attempt == 1
    assert len(task.attempts) == 1
    assert task.attempts[0].attempt_num == 1
    assert task.attempts[0].started_at is not None

    events = await SqliteEventStore(session).get_stream("run-1")
    status_events = [event for event in events if event.event_type == "task_status_changed"]
    assert len(status_events) == 1
    payload = json.loads(status_events[0].payload)
    assert payload["new_status"] == "building"
    assert payload["current_attempt"] == 1
    assert [attempt["attempt_num"] for attempt in payload["attempt_snapshots"]] == [1]


async def test_submit_projects_verifying_without_save_run(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)

    result = await service.submit_for_verification("run-1", "task-1")

    assert result.success is True
    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.VERIFYING
    assert task.current_attempt == 1
    assert len(task.attempts) == 1

    events = await SqliteEventStore(session).get_stream("run-1")
    verifying_events = [
        json.loads(event.payload)
        for event in events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "verifying"
    ]
    assert len(verifying_events) == 1
    assert verifying_events[0]["current_attempt"] == 1


async def test_complete_verification_projects_pass_without_save_run(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.set_grade("run-1", "task-1", "R1", "A", "complete")

    result = await service.complete_verification("run-1", "task-1")

    assert result.success is True
    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.COMPLETED
    assert task.attempts[0].outcome == "passed"
    assert task.attempts[0].completed_at is not None
    assert task.attempts[0].grade_snapshot[0].grade == "A"

    events = await SqliteEventStore(session).get_stream("run-1")
    completed_events = [
        json.loads(event.payload)
        for event in events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "completed"
    ]
    assert len(completed_events) == 1
    assert completed_events[0]["attempt_snapshots"][0]["outcome"] == "passed"


async def test_complete_verification_projects_revision_without_save_run(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.set_grade("run-1", "task-1", "R1", "D", "Needs work")

    result = await service.complete_verification("run-1", "task-1")

    assert result.success is True
    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.BUILDING
    assert task.current_attempt == 2
    assert len(task.attempts) == 2
    assert task.attempts[0].outcome == "revision_needed"
    assert task.attempts[0].completed_at is not None
    assert task.attempts[1].started_at is not None

    events = await SqliteEventStore(session).get_stream("run-1")
    building_events = [
        json.loads(event.payload)
        for event in events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "building"
    ]
    assert len(building_events) == 2
    assert building_events[-1]["current_attempt"] == 2
    assert [attempt["attempt_num"] for attempt in building_events[-1]["attempt_snapshots"]] == [
        1,
        2,
    ]


async def test_attempt_replay_preserves_explicit_attempt_update_fields(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "work.txt").write_text("initial\n")
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-m", "initial")
    start_commit = _git(repo, "rev-parse", "HEAD")

    service = WorkflowService(session)
    run = _make_simple_run()
    run.worktree_path = str(repo)
    run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
    run.agent_runner_config = {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
        "api_key": "secret",
    }
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    task = await service.get_task("run-1", "task-1")
    attempt_id = task.attempts[0].id
    await handle_update_latest_attempt(
        UpdateLatestAttemptCommand(
            run_id="run-1",
            task_id="task-1",
            attempt_id=attempt_id,
            builder_prompt="builder prompt text",
            verifier_prompt="verifier prompt text",
        ),
        create_wired_event_store_v2(session),
        session,
    )
    await session.commit()

    (repo / "work.txt").write_text("builder changes\n")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    end_commit = _git(repo, "rev-parse", "HEAD")
    assert end_commit != start_commit

    await service.set_grade("run-1", "task-1", "R1", "D", "Needs more proof")
    await service.complete_verification("run-1", "task-1")

    live_task = await service.get_task("run-1", "task-1")
    live_attempt = live_task.attempts[0]
    live_grade_snapshot = [item.model_dump(mode="json") for item in live_attempt.grade_snapshot]
    assert live_attempt.builder_prompt == "builder prompt text"
    assert live_attempt.verifier_prompt == "verifier prompt text"
    assert live_attempt.verifier_comment is not None
    assert live_attempt.grade_snapshot[0].grade == "D"
    assert live_attempt.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert live_attempt.agent_model == "gpt-5.3-codex"
    assert live_attempt.agent_settings == {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
    }
    assert live_attempt.start_commit == start_commit
    assert live_attempt.end_commit == end_commit

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    attempt_updates = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "attempt_updated"
    ]
    assert any(
        payload.get("agent_settings") == live_attempt.agent_settings
        and payload.get("start_commit") == start_commit
        for payload in attempt_updates
    )
    assert any(payload.get("end_commit") == end_commit for payload in attempt_updates)
    assert any(
        payload.get("grade_snapshot") == live_grade_snapshot
        and payload.get("verifier_comment") == live_attempt.verifier_comment
        for payload in attempt_updates
    )

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed_task = await service.get_task("run-1", "task-1")
    replayed_attempt = replayed_task.attempts[0]
    assert replayed_attempt.builder_prompt == live_attempt.builder_prompt
    assert replayed_attempt.verifier_prompt == live_attempt.verifier_prompt
    assert replayed_attempt.verifier_comment == live_attempt.verifier_comment
    assert [item.model_dump(mode="json") for item in replayed_attempt.grade_snapshot] == (
        live_grade_snapshot
    )
    assert replayed_attempt.agent_runner_type == live_attempt.agent_runner_type
    assert replayed_attempt.agent_model == live_attempt.agent_model
    assert replayed_attempt.agent_settings == live_attempt.agent_settings
    assert replayed_attempt.start_commit == live_attempt.start_commit
    assert replayed_attempt.end_commit == live_attempt.end_commit


async def test_trigger_recovery_projects_pause_and_attempt_snapshot_without_save_run(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_simple_run()
    run.routine_embedded = _embedded_simple_routine()
    failure_context = "validator crashed after exhausting retries"
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")

    await service.trigger_recovery("run-1", "task-1", failure_context)

    live_run = await service.get_run("run-1")
    live_task = await service.get_task("run-1", "task-1")
    assert live_run.status == RunStatus.PAUSED
    assert live_run.pause_reason == "recovery_triggered"
    assert live_task.status == TaskStatus.RECOVERING
    assert live_task.current_attempt == 1
    assert live_task.attempts[-1].verifier_comment == failure_context
    assert live_task.attempts[-1].builder_prompt is not None
    assert live_task.attempts[-1].builder_prompt.startswith("[RECOVERY PROMPT]")
    assert failure_context in live_task.attempts[-1].builder_prompt

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    recovery_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "recovering"
    ]
    assert len(recovery_events) == 1
    assert recovery_events[0]["current_attempt"] == 1
    assert recovery_events[0]["attempt_snapshots"][-1]["verifier_comment"] == failure_context
    assert recovery_events[0]["attempt_snapshots"][-1]["builder_prompt"].startswith(
        "[RECOVERY PROMPT]"
    )
    pause_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "run_status_changed"
        and json.loads(event.payload)["new_status"] == "paused"
    ]
    assert pause_events[-1]["pause_reason"] == "recovery_triggered"

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed_run = await service.get_run("run-1")
    replayed_task = await service.get_task("run-1", "task-1")
    assert replayed_run.status == RunStatus.PAUSED
    assert replayed_run.pause_reason == "recovery_triggered"
    assert replayed_task.status == TaskStatus.RECOVERING
    assert replayed_task.current_attempt == 1
    assert replayed_task.attempts[-1].verifier_comment == failure_context
    assert replayed_task.attempts[-1].builder_prompt == live_task.attempts[-1].builder_prompt


async def test_trigger_recovery_does_not_emit_run_status_when_already_paused(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_simple_run()
    run.routine_embedded = _embedded_simple_routine()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.apply_pause_run("run-1", reason="manual_pause")
    events_before = await SqliteEventStore(session).get_stream("run-1")
    run_status_count_before = sum(
        1 for event in events_before if event.event_type == "run_status_changed"
    )

    await service.trigger_recovery("run-1", "task-1", "crash while paused")

    paused_run = await service.get_run("run-1")
    assert paused_run.status == RunStatus.PAUSED
    assert paused_run.pause_reason == "manual_pause"
    recovering_task = await service.get_task("run-1", "task-1")
    assert recovering_task.status == TaskStatus.RECOVERING
    events_after = await SqliteEventStore(session).get_stream("run-1")
    run_status_count_after = sum(
        1 for event in events_after if event.event_type == "run_status_changed"
    )
    assert run_status_count_after == run_status_count_before


async def test_complete_recovery_retry_projects_attempts_and_resumes_without_save_run(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_simple_run()
    run.routine_embedded = _embedded_simple_routine()
    run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
    run.agent_runner_config = {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
        "api_key": "secret",
    }
    failure_context = "validator crashed before retry"
    recovery_notes = "Configuration repaired; retry the task."
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await session.execute(
        text("UPDATE attempts SET end_commit = 'prev-end' WHERE task_id = 'task-1'")
    )
    await session.commit()
    await service.trigger_recovery("run-1", "task-1", failure_context)

    result = await service.complete_recovery_retry("run-1", "task-1", recovery_notes)

    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING
    live_run = await service.get_run("run-1")
    live_task = await service.get_task("run-1", "task-1")
    assert live_run.status == RunStatus.ACTIVE
    assert live_run.pause_reason is None
    assert live_run.last_error is None
    assert live_task.status == TaskStatus.BUILDING
    assert live_task.current_attempt == 2
    assert [attempt.attempt_num for attempt in live_task.attempts] == [1, 2]
    assert live_task.attempts[0].verifier_comment == recovery_notes
    assert live_task.attempts[0].end_commit == "prev-end"
    assert live_task.attempts[1].agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert live_task.attempts[1].agent_model == "gpt-5.3-codex"
    assert live_task.attempts[1].agent_settings == {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
    }
    assert live_task.attempts[1].start_commit == "prev-end"

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    retry_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "building"
        and len(json.loads(event.payload)["attempt_snapshots"]) == 2
    ]
    assert len(retry_events) == 1
    retry_payload = retry_events[0]
    assert retry_payload["current_attempt"] == 2
    assert retry_payload["attempt_snapshots"][0]["verifier_comment"] == recovery_notes
    assert retry_payload["attempt_snapshots"][1]["agent_runner_type"] == "cli_subprocess"
    assert retry_payload["attempt_snapshots"][1]["agent_model"] == "gpt-5.3-codex"
    assert retry_payload["attempt_snapshots"][1]["agent_settings"] == {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
    }
    assert retry_payload["attempt_snapshots"][1]["start_commit"] == "prev-end"
    active_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "run_status_changed"
        and json.loads(event.payload)["new_status"] == "active"
    ]
    assert active_events[-1]["old_status"] == "paused"
    assert active_events[-1]["pause_reason"] is None
    assert active_events[-1]["last_error"] is None

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed_run = await service.get_run("run-1")
    replayed_task = await service.get_task("run-1", "task-1")
    assert replayed_run.status == RunStatus.ACTIVE
    assert replayed_run.pause_reason is None
    assert replayed_run.last_error is None
    assert replayed_task.status == TaskStatus.BUILDING
    assert replayed_task.current_attempt == 2
    assert [attempt.attempt_num for attempt in replayed_task.attempts] == [1, 2]
    assert replayed_task.attempts[0].verifier_comment == recovery_notes
    assert replayed_task.attempts[0].end_commit == "prev-end"
    assert replayed_task.attempts[1].agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert replayed_task.attempts[1].agent_model == "gpt-5.3-codex"
    assert replayed_task.attempts[1].agent_settings == {
        "model": "gpt-5.3-codex",
        "temperature": 0.2,
    }
    assert replayed_task.attempts[1].start_commit == "prev-end"


async def test_complete_recovery_skip_projects_attempt_step_and_run_without_save_run(
    session: AsyncSession,
) -> None:
    completed_at = datetime(2025, 1, 15, 13, 30, 0, tzinfo=timezone.utc)
    service = WorkflowService(session, clock=_FixedClock(completed_at))
    run = _make_simple_run()
    run.routine_embedded = _embedded_simple_routine()
    failure_context = "validator crashed before skip"
    recovery_notes = "Task is non-critical; skip it."
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.trigger_recovery("run-1", "task-1", failure_context)

    result = await service.complete_recovery_skip("run-1", "task-1", recovery_notes)

    assert result.success is True
    assert result.new_status == TaskStatus.COMPLETED
    live_run = await service.get_run("run-1")
    live_task = await service.get_task("run-1", "task-1")
    assert live_run.status == RunStatus.COMPLETED
    assert live_run.pause_reason is None
    assert live_run.last_error is None
    assert live_run.current_step_index == 1
    assert live_run.steps[0].completed is True
    assert live_task.status == TaskStatus.COMPLETED
    assert live_task.current_attempt == 1
    assert live_task.attempts[-1].outcome == "skipped"
    assert live_task.attempts[-1].verifier_comment == recovery_notes
    assert live_task.attempts[-1].completed_at == completed_at

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    skip_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "completed"
    ]
    assert len(skip_events) == 1
    skip_payload = skip_events[0]
    assert skip_payload["old_status"] == "recovering"
    assert skip_payload["current_attempt"] == 1
    assert skip_payload["attempt_snapshots"][-1]["outcome"] == "skipped"
    assert skip_payload["attempt_snapshots"][-1]["verifier_comment"] == recovery_notes
    assert skip_payload["attempt_snapshots"][-1]["completed_at"] == "2025-01-15T13:30:00Z"
    event_types = [event.event_type for event in stored_events]
    assert event_types.count("step_completed") == 1
    run_status_payloads = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "run_status_changed"
    ]
    assert any(
        payload["old_status"] == "paused"
        and payload["new_status"] == "active"
        and payload["pause_reason"] is None
        for payload in run_status_payloads
    )
    assert run_status_payloads[-1]["new_status"] == "completed"

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed_run = await service.get_run("run-1")
    replayed_task = await service.get_task("run-1", "task-1")
    assert replayed_run.status == RunStatus.COMPLETED
    assert replayed_run.pause_reason is None
    assert replayed_run.last_error is None
    assert replayed_run.current_step_index == 1
    assert replayed_run.steps[0].completed is True
    assert replayed_task.status == TaskStatus.COMPLETED
    assert replayed_task.current_attempt == 1
    assert replayed_task.attempts[-1].outcome == "skipped"
    assert replayed_task.attempts[-1].verifier_comment == recovery_notes
    assert replayed_task.attempts[-1].completed_at == completed_at


async def test_complete_recovery_abandon_projects_failed_attempt_without_save_run(
    session: AsyncSession,
) -> None:
    completed_at = datetime(2025, 1, 15, 12, 45, 0, tzinfo=timezone.utc)
    service = WorkflowService(session, clock=_FixedClock(completed_at))
    run = _make_simple_run()
    run.routine_embedded = _embedded_simple_routine()
    failure_context = "validator crashed before abandon"
    recovery_notes = "Cannot recover safely; abandon the task."
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.trigger_recovery("run-1", "task-1", failure_context)

    result = await service.complete_recovery_abandon("run-1", "task-1", recovery_notes)

    assert result.success is True
    assert result.new_status == TaskStatus.FAILED
    live_run = await service.get_run("run-1")
    live_task = await service.get_task("run-1", "task-1")
    assert live_run.status == RunStatus.FAILED
    assert live_run.steps[0].completed is True
    assert live_task.status == TaskStatus.FAILED
    assert live_task.current_attempt == 1
    assert live_task.attempts[-1].outcome == "failed"
    assert live_task.attempts[-1].verifier_comment == recovery_notes
    assert live_task.attempts[-1].completed_at == completed_at

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    abandon_events = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "task_status_changed"
        and json.loads(event.payload)["new_status"] == "failed"
    ]
    assert len(abandon_events) == 1
    abandon_payload = abandon_events[0]
    assert abandon_payload["old_status"] == "recovering"
    assert abandon_payload["current_attempt"] == 1
    assert abandon_payload["attempt_snapshots"][-1]["outcome"] == "failed"
    assert abandon_payload["attempt_snapshots"][-1]["verifier_comment"] == recovery_notes
    assert abandon_payload["attempt_snapshots"][-1]["completed_at"] == "2025-01-15T12:45:00Z"
    event_types = [event.event_type for event in stored_events]
    assert event_types.count("step_completed") == 1
    run_status_payloads = [
        json.loads(event.payload)
        for event in stored_events
        if event.event_type == "run_status_changed"
    ]
    assert run_status_payloads[-1]["new_status"] == "failed"

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed_task = await service.get_task("run-1", "task-1")
    replayed_run = await service.get_run("run-1")
    assert replayed_run.status == RunStatus.FAILED
    assert replayed_run.steps[0].completed is True
    assert replayed_task.status == TaskStatus.FAILED
    assert replayed_task.current_attempt == 1
    assert replayed_task.attempts[-1].outcome == "failed"
    assert replayed_task.attempts[-1].verifier_comment == recovery_notes
    assert replayed_task.attempts[-1].completed_at == completed_at


async def test_recovery_retry_rejects_non_recovering_task_through_policy(
    service: WorkflowService,
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run(run.id)

    with pytest.raises(InvalidTransitionError, match="recovery"):
        await service.complete_recovery_retry(run.id, "task-1", "operator notes")


async def test_core_lifecycle_replays_from_events_v2(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.set_grade("run-1", "task-1", "R1", "A", "complete")
    await service.complete_verification("run-1", "task-1")

    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    stored_events = await SqliteEventStore(session).get_stream("run-1")
    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()

    replayed = await service.get_task("run-1", "task-1")
    assert replayed.status == TaskStatus.COMPLETED
    assert replayed.checklist[0].status == ChecklistStatus.DONE
    assert replayed.checklist[0].grade == "A"
    assert replayed.current_attempt == 1
    assert len(replayed.attempts) == 1
    assert replayed.attempts[0].outcome == "passed"


async def test_set_worktree_path_updates_projection_and_events_v2(
    service: WorkflowService, session: AsyncSession, tmp_path: Path
) -> None:
    run = _make_simple_run()
    await service.create_run(run)

    worktree_path = str(tmp_path / "run-1")
    updated = await service.set_worktree_path("run-1", worktree_path, "abc123")

    assert updated.worktree_path == worktree_path
    assert updated.source_branch_sha == "abc123"
    reloaded = await service.get_run("run-1")
    assert reloaded.worktree_path == worktree_path
    assert reloaded.source_branch_sha == "abc123"

    events = await SqliteEventStore(session).get_stream("run-1")
    worktree_events = [event for event in events if event.event_type == "run_worktree_updated"]
    assert len(worktree_events) == 1
    payload = json.loads(worktree_events[0].payload)
    assert payload["worktree_path"] == worktree_path
    assert payload["source_branch_sha"] == "abc123"


async def test_error_propagation(service: WorkflowService) -> None:
    """Domain errors propagate correctly."""
    with pytest.raises(RunNotFoundError):
        await service.get_run("nonexistent")

    with pytest.raises(RunNotFoundError):
        await service.apply_start_run("nonexistent")


async def test_task_not_found(service: WorkflowService) -> None:
    run = _make_simple_run()
    await service.create_run(run)

    with pytest.raises(TaskNotFoundError):
        await service.get_task("run-1", "nonexistent-task")


async def test_checklist_item_not_found(service: WorkflowService) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    with pytest.raises(ChecklistItemNotFoundError):
        await service.update_checklist_item(
            "run-1", "task-1", "nonexistent-req", ChecklistStatus.DONE
        )


async def test_update_checklist_item_updates_projection_and_events_v2(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    item = await service.update_checklist_item(
        "run-1", "task-1", "R1", ChecklistStatus.DONE, "implemented"
    )

    assert item.req_id == "R1"
    assert item.status == ChecklistStatus.DONE
    assert item.note == "implemented"
    reloaded = await service.get_task("run-1", "task-1")
    assert reloaded.checklist[0].status == ChecklistStatus.DONE
    assert reloaded.checklist[0].note == "implemented"

    events = await SqliteEventStore(session).get_stream("run-1")
    checklist_events = [event for event in events if event.event_type == "checklist_item_updated"]
    assert len(checklist_events) == 1
    payload = json.loads(checklist_events[0].payload)
    assert payload["task_id"] == "task-1"
    assert payload["req_id"] == "R1"
    assert payload["status"] == "done"
    assert payload["note"] == "implemented"


async def test_set_grade_not_found(service: WorkflowService) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")

    with pytest.raises(ChecklistItemNotFoundError):
        await service.set_grade("run-1", "task-1", "nonexistent-req", "A")


async def test_set_grade_updates_projection_and_events_v2(
    service: WorkflowService, session: AsyncSession
) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")

    item = await service.set_grade("run-1", "task-1", "R1", "A", "complete")

    assert item.req_id == "R1"
    assert item.grade == "A"
    assert item.grade_reason == "complete"
    reloaded = await service.get_task("run-1", "task-1")
    assert reloaded.checklist[0].grade == "A"
    assert reloaded.checklist[0].grade_reason == "complete"

    events = await SqliteEventStore(session).get_stream("run-1")
    grade_events = [event for event in events if event.event_type == "checklist_item_graded"]
    assert len(grade_events) == 1
    payload = json.loads(grade_events[0].payload)
    assert payload["task_id"] == "task-1"
    assert payload["req_id"] == "R1"
    assert payload["grade"] == "A"
    assert payload["grade_reason"] == "complete"


async def test_flexible_numeric_req_id_formats(service: WorkflowService) -> None:
    """Numeric checklist IDs should accept R1/R-01/1 style inputs."""
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    # Update using dashed format resolves to canonical checklist item R1.
    item = await service.update_checklist_item("run-1", "task-1", "R-01", ChecklistStatus.DONE)
    assert item.req_id == "R1"
    assert item.status == ChecklistStatus.DONE

    await service.submit_for_verification("run-1", "task-1")

    # Grade using numeric-only format resolves to the same item.
    graded = await service.set_grade("run-1", "task-1", "1", "A", "Flexible ID mapping works")
    assert graded.req_id == "R1"
    assert graded.grade == "A"


async def test_multi_step_routine(service: WorkflowService) -> None:
    """Test with a multi-step routine created from YAML."""
    routine = load_routine_from_path(FIXTURES / "valid_complete.yaml")
    run = create_run_from_routine(
        routine=routine,
        repo_name="proj-1",
        source_branch="main",
        config={"feature_name": "auth"},
        routine_source=RoutineSource.LOCAL,
    ).model_copy(
        update={"execution_mode": "legacy", "agent_runner_type": AgentRunnerType.CLI_SUBPROCESS}
    )

    created = await service.create_run(run)
    assert len(created.steps) == 2
    assert len(created.steps[0].tasks) == 1
    assert len(created.steps[1].tasks) == 2

    await service.apply_start_run(created.id)
    task_id = created.steps[0].tasks[0].id

    result = await service.start_task(created.id, task_id)
    assert result.success is True

    task = await service.get_task(created.id, task_id)
    assert task.status == TaskStatus.BUILDING


async def test_list_runs(service: WorkflowService) -> None:
    run = _make_simple_run()
    await service.create_run(run)

    runs = await service.list_runs()
    assert len(runs) == 1
    assert runs[0].id == "run-1"


async def test_list_runs_by_repo(service: WorkflowService) -> None:
    run = _make_simple_run()
    await service.create_run(run)

    runs = await service.list_runs_by_repo("proj-1")
    assert len(runs) == 1

    runs = await service.list_runs_by_repo("other-project")
    assert len(runs) == 0


async def test_delete_run(service: WorkflowService, session: AsyncSession) -> None:
    run = _make_simple_run()
    await service.create_run(run)
    await service.delete_run("run-1")

    with pytest.raises(RunNotFoundError):
        await service.get_run("run-1")

    store = SqliteEventStore(session)
    events = await store.get_stream("run-1")
    deleted_events = [event for event in events if event.event_type == "run_deleted"]
    assert len(deleted_events) == 1


async def test_delete_run_without_gc_fails_before_appending_tombstone(
    session: AsyncSession,
) -> None:
    service = WorkflowService(session)
    await service.create_run(_make_simple_run())

    with pytest.raises(ArtifactGarbageCollectionConfigurationError):
        await service.delete_run("run-1")

    assert not [
        event
        for event in await SqliteEventStore(session).get_stream("run-1")
        if event.event_type == "run_deleted"
    ]


async def test_delete_run_preserves_old_artifact_referenced_by_retained_run(
    session: AsyncSession, tmp_path: Path
) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    retained = await store.put(b"retained", media_type="text/plain")
    blob = root / "sha256" / retained.content_hash[7:9] / retained.content_hash[9:]
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    service = WorkflowService(
        session, clock=_FixedClock(now), artifact_gc=ArtifactGarbageCollector(root)
    )
    await service.create_run(_make_simple_run())
    await service.create_run(_make_simple_run().model_copy(update={"id": "run-2"}))
    event = EventEnvelope(
        event_id="retained-output",
        run_id="run-2",
        position=1,
        event_type="output_record_accepted",
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=now,
        payload=canonical_event_payload("output_record_accepted", _check_result_payload(retained)),
    )
    await GraphEventStore(session).append_events(
        "run-2",
        0,
        [
            event.model_copy(
                update={
                    "event_id": "check-node",
                    "event_type": "node_created",
                    "payload": {"node_id": "check-node", "kind": "check", "state": "planned"},
                }
            ),
            event,
        ],
    )
    await session.commit()

    statements: list[str] = []

    def capture_sql(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(" ".join(statement.split()).upper())

    async_engine = session.bind
    assert isinstance(async_engine, AsyncEngine)
    sqlalchemy_event.listen(async_engine.sync_engine, "before_cursor_execute", capture_sql)
    try:
        await service.delete_run("run-1")
    finally:
        sqlalchemy_event.remove(async_engine.sync_engine, "before_cursor_execute", capture_sql)

    assert await store.read(retained) == b"retained"
    reference_probes = [
        statement for statement in statements if "GRAPH_ARTIFACT_REFERENCES" in statement
    ]
    assert reference_probes
    assert all(" JOIN RUNS " in statement for statement in reference_probes)
    assert all(" IN (" not in statement for statement in reference_probes)
    assert not any(
        "FROM RUNS" in statement and "ORDER BY RUNS.CREATED_AT DESC" in statement
        for statement in statements
    )


async def test_delete_run_sweeps_old_unreferenced_artifacts_after_tombstone(
    session: AsyncSession, tmp_path: Path
) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    ref = await store.put(b"orphan", media_type="text/plain")
    blob = tmp_path / "artifacts" / "sha256" / ref.content_hash[7:9] / ref.content_hash[9:]
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    service = WorkflowService(
        session,
        clock=_FixedClock(now),
        artifact_gc=ArtifactGarbageCollector(tmp_path / "artifacts"),
    )
    await service.create_run(_make_simple_run())

    await service.delete_run("run-1")

    with pytest.raises(ArtifactNotFoundError):
        await store.read(ref)
    events = await SqliteEventStore(session).get_stream("run-1")
    assert [event.event_type for event in events].count("run_deleted") == 1


async def test_delete_run_keeps_committed_tombstone_when_artifact_sweep_fails(
    session: AsyncSession, tmp_path: Path
) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    root = tmp_path / "artifacts"
    store = FilesystemArtifactStore(root)
    ref = await store.put(b"orphan", media_type="text/plain")
    blob = root / "sha256" / ref.content_hash[7:9] / ref.content_hash[9:]
    old_timestamp = (now - timedelta(days=2)).timestamp()
    os.utime(blob, (old_timestamp, old_timestamp))
    blob.parent.chmod(0o500)
    service = WorkflowService(
        session,
        clock=_FixedClock(now),
        artifact_gc=ArtifactGarbageCollector(root),
    )
    await service.create_run(_make_simple_run())

    try:
        with pytest.raises(ArtifactGarbageCollectionError):
            await service.delete_run("run-1")
    finally:
        blob.parent.chmod(0o700)

    events = await SqliteEventStore(session).get_stream("run-1")
    assert [event.event_type for event in events].count("run_deleted") == 1


async def test_delete_run_not_found(service: WorkflowService) -> None:
    with pytest.raises(RunNotFoundError):
        await service.delete_run("missing-run")


async def test_revision_cycle(service: WorkflowService) -> None:
    """Test revision: fail grades -> go back to BUILDING -> fix -> pass."""
    run = _make_simple_run()
    await service.create_run(run)
    await service.apply_start_run("run-1")
    await service.start_task("run-1", "task-1")

    # Pass checklist gate
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")

    # Set failing grade
    await service.set_grade("run-1", "task-1", "R1", "D", "Needs improvement")

    # Complete verification -> should trigger revision
    result = await service.complete_verification("run-1", "task-1")
    assert result.new_status == TaskStatus.BUILDING  # Revision

    task = await service.get_task("run-1", "task-1")
    assert task.current_attempt == 2

    # Fix grade and retry
    await service.update_checklist_item("run-1", "task-1", "R1", ChecklistStatus.DONE)
    await service.submit_for_verification("run-1", "task-1")
    await service.set_grade("run-1", "task-1", "R1", "A")
    result = await service.complete_verification("run-1", "task-1")
    assert result.new_status == TaskStatus.COMPLETED


def _make_failed_run_with_downstream() -> Run:
    now = datetime(2025, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    return Run(
        execution_mode="legacy",
        id="run-recover-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.FAILED,
        routine_id="recover-routine",
        routine_source=RoutineSource.LOCAL,
        current_step_index=0,
        completed_at=now,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                completed=True,
                tasks=[
                    TaskState(
                        id="task-1",
                        config_id="T-01",
                        status=TaskStatus.FAILED,
                        current_attempt=2,
                        max_attempts=2,
                        checklist=[
                            ChecklistItem(
                                req_id="R1",
                                desc="Target task requirement",
                                priority=Priority.CRITICAL,
                                status=ChecklistStatus.DONE,
                            )
                        ],
                    ),
                    TaskState(
                        id="task-2",
                        config_id="T-02",
                        status=TaskStatus.COMPLETED,
                        current_attempt=1,
                        max_attempts=2,
                        checklist=[
                            ChecklistItem(
                                req_id="R2",
                                desc="Downstream requirement",
                                priority=Priority.EXPECTED,
                                status=ChecklistStatus.DONE,
                                note="kept note",
                            )
                        ],
                    ),
                ],
            )
        ],
        created_at=now,
        updated_at=now,
    )


async def _rebuild_run_from_events(
    session: AsyncSession,
    service: WorkflowService,
    run_id: str,
) -> Run:
    stored_events = await SqliteEventStore(session).get_stream(run_id)
    await session.execute(text("DELETE FROM attempts"))
    await session.execute(text("DELETE FROM tasks"))
    await session.execute(text("DELETE FROM steps"))
    await session.execute(text("DELETE FROM runs"))
    await session.commit()

    workflow_events = [
        deserialize_event(event.event_type, event.payload) for event in stored_events
    ]
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    registry.register(TaskStateProjector())
    await registry.rebuild_all(workflow_events, session)
    await session.commit()
    return await service.get_run(run_id)


async def _seed_historical_run_status(session: AsyncSession, run: Run) -> None:
    await create_wired_event_store_v2(session, include_outbox=False).append(
        [
            RunStatusChanged(
                run_id=run.id,
                event_type="run_status_changed",
                old_status=RunStatus.DRAFT,
                new_status=run.status,
                pause_reason=run.pause_reason,
                last_error=run.last_error,
            )
        ]
    )
    await session.commit()


async def test_recover_run_accepts_paused_run(
    service: WorkflowService, session: AsyncSession
) -> None:
    """A PAUSED run can be recovered — e.g. user pauses to jump back to a failed task."""
    run = _make_failed_run_with_downstream()
    run.id = "run-paused-recover"
    run.status = RunStatus.PAUSED
    run.pause_reason = "manual_pause"
    run.completed_at = None
    await service.create_run(run)
    await _seed_historical_run_status(session, run)

    result = await service.recover_run("run-paused-recover", "task-1")
    assert result.status == "paused"
    assert result.pause_reason == "recovered"


async def test_recover_run_resets_target_and_downstream(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_failed_run_with_downstream()
    await service.create_run(run)
    await _seed_historical_run_status(session, run)

    result = await service.recover_run("run-recover-1", "task-1", additional_attempts=1)
    updated = await service.get_run("run-recover-1")

    assert result.status == "paused"
    assert result.pause_reason == "recovered"
    assert updated.status == RunStatus.PAUSED
    assert updated.pause_reason == "recovered"
    assert updated.completed_at is None

    target = updated.steps[0].tasks[0]
    assert target.status == TaskStatus.BUILDING
    assert target.max_attempts == 3
    assert target.current_attempt == 1
    assert len(target.attempts) == 1

    downstream = updated.steps[0].tasks[1]
    assert downstream.status == TaskStatus.PENDING
    assert downstream.current_attempt == 0
    assert downstream.attempts == []
    assert downstream.checklist[0].status == ChecklistStatus.OPEN
    assert downstream.checklist[0].note is None
    assert updated.steps[0].completed is False

    events = await SqliteEventStore(session).get_stream("run-recover-1")
    event_types = [event.event_type for event in events]
    assert "run_step_backward" in event_types
    assert event_types.count("task_reverted") == 2
    assert event_types[-1] == "run_status_changed"

    replayed = await _rebuild_run_from_events(session, service, "run-recover-1")
    assert replayed.status == RunStatus.PAUSED
    assert replayed.pause_reason == "recovered"
    assert replayed.completed_at is None
    assert replayed.current_step_index == 0

    replayed_target = replayed.steps[0].tasks[0]
    assert replayed_target.status == TaskStatus.BUILDING
    assert replayed_target.max_attempts == 3
    assert replayed_target.current_attempt == 1
    assert len(replayed_target.attempts) == 1

    replayed_downstream = replayed.steps[0].tasks[1]
    assert replayed_downstream.status == TaskStatus.PENDING
    assert replayed_downstream.current_attempt == 0
    assert replayed_downstream.attempts == []
    assert replayed_downstream.checklist[0].status == ChecklistStatus.OPEN
    assert replayed_downstream.checklist[0].note is None
    assert replayed.steps[0].completed is False


async def test_stale_recovery_reloads_competing_attempt_budget(
    tmp_path: Path,
) -> None:
    """A stale service cannot overwrite a recovery accepted by another session."""
    engine = create_engine(tmp_path / "stale-recovery.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as first, sessions() as competitor:
            stale_service = WorkflowService(first)
            competing_service = WorkflowService(competitor)
            run = _make_failed_run_with_downstream()
            await competing_service.create_run(run)
            await _seed_historical_run_status(competitor, run)

            stale = await stale_service.get_run(run.id)
            assert stale.steps[0].tasks[0].max_attempts == 2
            await first.commit()  # retain the identity-map snapshot without a read lock

            await competing_service.recover_run(
                run.id,
                "task-1",
                additional_attempts=3,
                reset_branch=False,
            )

            await stale_service.recover_run(
                run.id,
                "task-1",
                additional_attempts=1,
                reset_branch=False,
            )

            accepted = await stale_service.get_run(run.id)
            # The second request is reevaluated from the accepted recovery. It
            # adds its own budget/attempt instead of restoring the stale values.
            assert accepted.steps[0].tasks[0].max_attempts == 6
            assert accepted.steps[0].tasks[0].current_attempt == 2
    finally:
        await engine.dispose()


async def test_reset_path_recovery_redecides_after_competing_acceptance(
    tmp_path: Path,
) -> None:
    """The reset receipt commit cannot expose a stale recovery decision."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    engine = create_engine(tmp_path / "reset-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as first, sessions() as competitor:
            competing_service = WorkflowService(competitor)
            run = _make_failed_run_with_downstream()
            run.worktree_path = str(repo)
            await competing_service.create_run(run)
            await _seed_historical_run_status(competitor, run)

            async def accept_competing_recovery() -> None:
                await competing_service.recover_run(
                    run.id,
                    "task-1",
                    additional_attempts=6,
                    reset_branch=False,
                )

            class AfterResetCoordinator(WorktreeMutationCoordinator):
                fired = False

                async def run(
                    self, path: str | Path, operation: Callable[[], Awaitable[Any]]
                ) -> Any:
                    result = await super().run(path, operation)
                    if not self.fired:
                        self.fired = True
                        await accept_competing_recovery()
                    return result

            stale_service = WorkflowService(first, worktree_mutations=AfterResetCoordinator())
            await stale_service.recover_run(
                run.id,
                "task-1",
                additional_attempts=2,
            )

            accepted = await stale_service.get_run(run.id)
            target = accepted.steps[0].tasks[0]
            assert target.max_attempts == 10
            assert target.current_attempt == 2
    finally:
        await engine.dispose()


async def test_completion_reloads_steps_after_competing_rewind(tmp_path: Path) -> None:
    """Completion cannot use cached complete steps after another writer rewinds them."""
    engine = create_engine(tmp_path / "completion-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as first, sessions() as competitor:
            service = WorkflowService(first)
            run = _make_simple_run()
            run.id = "completion-race"
            run.status = RunStatus.ACTIVE
            run.steps = [
                StepState(
                    id=f"step-{index}",
                    config_id=f"S-{index}",
                    completed=True,
                    tasks=[
                        TaskState(
                            id=f"task-{index}",
                            config_id=f"T-{index}",
                            status=TaskStatus.COMPLETED,
                        )
                    ],
                )
                for index in (1, 2)
            ]
            await service.create_run(run)
            await _seed_historical_run_status(first, run)

            cached = await service.get_run(run.id)
            assert all(step.completed for step in cached.steps)
            await first.commit()

            await competitor.execute(
                text("UPDATE steps SET completed = 0 WHERE run_id = :run_id"),
                {"run_id": run.id},
            )
            await competitor.commit()

            with pytest.raises(InvalidTransitionError, match="unfinished steps remain"):
                await service.apply_complete_run(run.id)
            await first.rollback()

            current = await service.get_run(run.id)
            assert current.status == RunStatus.ACTIVE
            assert [step.completed for step in current.steps] == [False, False]
    finally:
        await engine.dispose()


async def _exercise_submission_reload_after_git_receipt(
    tmp_path: Path,
    submission_method: str,
    *,
    replace_attempt: bool = False,
) -> None:
    """A checklist change after the Git receipt defeats the stale submission."""
    repo = tmp_path / "submit-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    engine = create_engine(tmp_path / "submit-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as competitor:
            setup = WorkflowService(competitor)
            run = _make_simple_run()
            run.id = "submit-race"
            run.worktree_path = str(repo)
            await setup.create_run(run)
            await setup.apply_start_run(run.id)
            await setup.start_task(run.id, "task-1")
            await setup.update_checklist_item(run.id, "task-1", "R1", ChecklistStatus.DONE)
            (repo / "README.md").write_text("builder change\n")

            class CommitBarrierSession(AsyncSession):
                fired = False

                async def commit(self) -> None:
                    await super().commit()
                    if not self.fired:
                        self.fired = True
                        if replace_attempt:
                            await setup.apply_fail_run(run.id, "competing failure")
                            await setup.recover_run(
                                run.id,
                                "task-1",
                                additional_attempts=1,
                                reset_branch=False,
                            )
                            await setup.apply_resume_run(run.id)
                        else:
                            await setup.update_checklist_item(
                                run.id, "task-1", "R1", ChecklistStatus.OPEN
                            )

            async with CommitBarrierSession(bind=engine, expire_on_commit=False) as first:
                stale = WorkflowService(first)
                expected_error = InvalidTransitionError if replace_attempt else GateBlockedError
                with pytest.raises(expected_error) as blocked:
                    await getattr(stale, submission_method)(run.id, "task-1")
                expected_text = "replacement attempt" if replace_attempt else "checklist"
                assert expected_text in str(blocked.value).lower()
                await first.rollback()

            competitor.expire_all()
            current = await setup.get_run(run.id)
            task = current.steps[0].tasks[0]
            assert task.status == TaskStatus.BUILDING
            if replace_attempt:
                assert task.current_attempt == 2
                assert len(task.attempts) == 2
                assert task.attempts[-1].end_commit is None
            else:
                assert task.checklist[0].status == ChecklistStatus.OPEN
    finally:
        await engine.dispose()


async def test_submit_reloads_checklist_after_git_receipt_commit(tmp_path: Path) -> None:
    await _exercise_submission_reload_after_git_receipt(tmp_path, "submit_for_verification")


async def test_apply_submission_reloads_checklist_after_git_receipt_commit(
    tmp_path: Path,
) -> None:
    await _exercise_submission_reload_after_git_receipt(tmp_path, "apply_submission")


async def test_apply_submission_rejects_receipt_for_replacement_attempt(
    tmp_path: Path,
) -> None:
    await _exercise_submission_reload_after_git_receipt(
        tmp_path,
        "apply_submission",
        replace_attempt=True,
    )


async def test_submit_rejects_receipt_for_replacement_attempt(tmp_path: Path) -> None:
    await _exercise_submission_reload_after_git_receipt(
        tmp_path,
        "submit_for_verification",
        replace_attempt=True,
    )


async def test_backward_transition_reloads_competing_cursor_and_steps(tmp_path: Path) -> None:
    """A stale rewind cannot advance over a competitor's incomplete step zero."""
    engine = create_engine(tmp_path / "backward-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as first, sessions() as competitor:
            stale_service = WorkflowService(first)
            competing_service = WorkflowService(competitor)
            run = _make_simple_run()
            run.id = "backward-race"
            run.status = RunStatus.ACTIVE
            run.current_step_index = 2
            run.steps = [
                StepState(
                    id=f"step-{index}",
                    config_id=f"S-{index}",
                    completed=index < 2,
                    tasks=[
                        TaskState(
                            id=f"task-{index}",
                            config_id=f"T-{index}",
                            status=(TaskStatus.COMPLETED if index < 2 else TaskStatus.PENDING),
                        )
                    ],
                )
                for index in range(3)
            ]
            await competing_service.create_run(run)
            await _seed_historical_run_status(competitor, run)

            cached = await stale_service.get_run(run.id)
            assert cached.current_step_index == 2
            await first.commit()

            await competing_service.transition_backward(run.id, 0, "competing rewind")
            with pytest.raises(InvalidTransitionError):
                await stale_service.transition_backward(run.id, 1, "stale rewind")
            await first.rollback()

            first.expire_all()
            current = await stale_service.get_run(run.id)
            assert current.current_step_index == 0
            assert [step.completed for step in current.steps] == [False, False, False]
    finally:
        await engine.dispose()


async def test_recover_run_preserves_downstream_checklist_when_requested(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_failed_run_with_downstream()
    run.id = "run-recover-2"
    await service.create_run(run)
    await _seed_historical_run_status(session, run)

    await service.recover_run("run-recover-2", "task-1", preserve_checklist=True)
    updated = await service.get_run("run-recover-2")
    downstream = updated.steps[0].tasks[1]

    assert downstream.status == TaskStatus.PENDING
    assert downstream.checklist[0].status == ChecklistStatus.DONE
    assert downstream.checklist[0].note == "kept note"

    replayed = await _rebuild_run_from_events(session, service, "run-recover-2")
    replayed_downstream = replayed.steps[0].tasks[1]
    assert replayed_downstream.status == TaskStatus.PENDING
    assert replayed_downstream.checklist[0].status == ChecklistStatus.DONE
    assert replayed_downstream.checklist[0].note == "kept note"
