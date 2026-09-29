"""Integration tests for RunRepository."""

from datetime import datetime, timezone
from pathlib import Path

import pytest
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import (
    Priority,
    RoutineSource,
    RunStatus,
    TaskStatus,
    load_routine_from_path,
)
from orchestrator.db import (
    RunModel,
    RunRepository,
    create_engine,
    create_session_factory,
    delete_run,
    init_db,
    save_run,
)
from orchestrator.state import (
    ChecklistItem,
    ModelTokenUsage,
    Run,
    RunNotFoundError,
    StepState,
    TaskState,
    create_run_from_routine,
)
from orchestrator.state import TransitionTracker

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
def repo(session: AsyncSession) -> RunRepository:
    return RunRepository(session)


def _make_simple_run(run_id: str = "run-1") -> Run:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        id=run_id,
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.DRAFT,
        routine_id="simple-routine",
        routine_source=RoutineSource.LOCAL,
        config={"feature": "auth"},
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


async def test_save_and_get_simple_run(repo: RunRepository) -> None:
    run = _make_simple_run()
    await save_run(repo.session, run)
    loaded = await repo.get("run-1")

    assert loaded.id == "run-1"
    assert loaded.repo_name == "proj-1"
    assert loaded.status == RunStatus.DRAFT
    assert loaded.routine_id == "simple-routine"
    assert loaded.routine_source == RoutineSource.LOCAL
    assert loaded.config == {"feature": "auth"}
    assert loaded.steps == []


async def test_save_and_get_child_run_parent_task_link(repo: RunRepository) -> None:
    parent = _make_simple_run("parent-run")
    child = _make_simple_run("child-run")
    child.parent_run_id = "parent-run"
    child.parent_task_id = "parent-task"

    await save_run(repo.session, parent)
    await save_run(repo.session, child)

    loaded = await repo.get("child-run")
    assert loaded.parent_run_id == "parent-run"
    assert loaded.parent_task_id == "parent-task"


async def test_save_and_get_transition_tracker_counts(repo: RunRepository) -> None:
    run = _make_simple_run("tracker-run")
    run.transition_tracker = TransitionTracker(counts={"S-02->S-01": 2})

    await save_run(repo.session, run)

    loaded = await repo.get("tracker-run")
    assert loaded.transition_tracker is not None
    assert loaded.transition_tracker.counts == {"S-02->S-01": 2}
    assert loaded.transition_tracker.can_transition("S-02", "S-01", max_iterations=2) is False


async def test_save_and_get_complex_run(repo: RunRepository) -> None:
    """Run-level graph usage and timing survive a repository round trip."""
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    run = Run(
        id="run-complex",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        routine_id="complete-routine",
        routine_source=RoutineSource.LOCAL,
        routine_sha="abc123",
        token_usage_by_model=[
            ModelTokenUsage(
                model="model-a", gen_ai_usage_input_tokens=500, gen_ai_usage_output_tokens=200
            ),
            ModelTokenUsage(
                model="model-b", gen_ai_usage_input_tokens=300, gen_ai_usage_output_tokens=100
            ),
        ],
        created_at=now,
        updated_at=now,
        started_at=now,
        total_duration_ms=15000,
    )
    await save_run(repo.session, run)
    loaded = await repo.get("run-complex")
    assert loaded.status == RunStatus.ACTIVE
    assert loaded.routine_sha == "abc123"
    assert loaded.total_tokens_read == 800
    assert loaded.total_tokens_write == 300
    assert loaded.total_duration_ms == 15000
    assert loaded.steps == []


async def test_update_and_resave(repo: RunRepository) -> None:
    run = _make_simple_run()
    await save_run(repo.session, run)

    loaded = await repo.get("run-1")
    loaded.status = RunStatus.ACTIVE
    loaded.started_at = datetime(2025, 1, 15, 11, 0, 0, tzinfo=timezone.utc)

    await save_run(repo.session, loaded)
    reloaded = await repo.get("run-1")

    assert reloaded.status == RunStatus.ACTIVE
    assert reloaded.started_at is not None


async def test_list_all(repo: RunRepository) -> None:
    await save_run(repo.session, _make_simple_run("run-1"))
    await save_run(repo.session, _make_simple_run("run-2"))

    runs = await repo.list_all()
    assert len(runs) == 2
    ids = {r.id for r in runs}
    assert ids == {"run-1", "run-2"}


async def test_list_all_tolerates_legacy_runner_type_markers(
    session: AsyncSession,
    repo: RunRepository,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    session.add_all(
        (
            RunModel(
                id="legacy-script-run",
                repo_name="proj-1",
                status="completed",
                runner_type="script",
                runner_config={},
                config={},
                created_at=now,
                updated_at=now,
            ),
            RunModel(
                id="legacy-user-managed-run",
                repo_name="proj-1",
                status="completed",
                runner_type="user_managed",
                runner_config={},
                config={},
                created_at=now,
                updated_at=now,
            ),
        )
    )
    await session.flush()

    with caplog.at_level("WARNING", logger="orchestrator.db.access.repositories"):
        runs = await repo.list_all()
        script_run = await repo.get("legacy-script-run")
        user_managed_run = await repo.get("legacy-user-managed-run")

    assert {run.id for run in runs} == {"legacy-script-run", "legacy-user-managed-run"}
    assert script_run.agent_runner_type is None
    assert user_managed_run.agent_runner_type is None
    assert "Unknown persisted agent runner type" not in caplog.text


async def test_list_by_repo(repo: RunRepository) -> None:
    run1 = _make_simple_run("run-1")
    run2 = _make_simple_run("run-2")
    run2.repo_name = "proj-2"
    await save_run(repo.session, run1)
    await save_run(repo.session, run2)

    proj1_runs = await repo.list_by_repo("proj-1")
    assert len(proj1_runs) == 1
    assert proj1_runs[0].id == "run-1"


async def test_list_by_status(repo: RunRepository) -> None:
    run1 = _make_simple_run("run-1")
    run2 = _make_simple_run("run-2")
    run2.status = RunStatus.ACTIVE
    await save_run(repo.session, run1)
    await save_run(repo.session, run2)

    draft_runs = await repo.list_by_status(RunStatus.DRAFT)
    assert len(draft_runs) == 1
    assert draft_runs[0].id == "run-1"


async def test_delete(repo: RunRepository) -> None:
    await save_run(repo.session, _make_simple_run())
    await delete_run(repo.session, "run-1")

    with pytest.raises(RunNotFoundError):
        await repo.get("run-1")


async def test_get_nonexistent_raises(repo: RunRepository) -> None:
    with pytest.raises(RunNotFoundError):
        await repo.get("nonexistent")


async def test_delete_nonexistent_raises(repo: RunRepository) -> None:
    with pytest.raises(RunNotFoundError):
        await delete_run(repo.session, "nonexistent")


async def test_factory_created_run_roundtrips(repo: RunRepository) -> None:
    """Runs created via create_run_from_routine should survive save/load."""
    routine = load_routine_from_path(FIXTURES / "valid_complete.yaml")
    run = create_run_from_routine(
        routine=routine,
        repo_name="proj-1",
        source_branch="main",
        config={"feature_name": "auth"},
        routine_source=RoutineSource.LOCAL,
        routine_sha="deadbeef",
    )

    await save_run(repo.session, run)
    loaded = await repo.get(run.id)

    assert loaded.repo_name == "proj-1"
    assert loaded.routine_id == "complete-routine"
    assert loaded.routine_sha == "deadbeef"
    assert loaded.config == {"feature_name": "auth", "branch": "main"}
    assert loaded.steps == []


async def test_list_empty(repo: RunRepository) -> None:
    runs = await repo.list_all()
    assert runs == []
