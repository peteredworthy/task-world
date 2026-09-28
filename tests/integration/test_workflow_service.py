"""Integration tests for WorkflowService."""

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from collections.abc import AsyncGenerator

from sqlalchemy import event as sqlalchemy_event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from orchestrator.config import (
    AgentRunnerType,
    ChecklistStatus,
    Priority,
    RoutineSource,
    RunStatus,
    TaskStatus,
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
)
from orchestrator.state.errors import (
    RunNotFoundError,
    TaskNotFoundError,
)
from orchestrator.state.models import ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow.service import WorkflowService
from orchestrator.workflow import (
    GateBlockedError,
    InvalidTransitionError,
    RunStatusChanged,
    deserialize_event,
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
