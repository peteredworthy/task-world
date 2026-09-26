"""Legacy lifecycle effects survive a failed delivery using real SQLite and files."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestrator.config import AgentRunnerType, RoutineSource, RunStatus, TaskStatus
from orchestrator.config.models import EnvFileSpec
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.envfiles import EnvFileLifecycle, EnvFileStore
from orchestrator.state.models import Run, StepState, TaskState
from orchestrator.workflow import InvalidTransitionError, WorkflowService


class _PausedRunEnd(EnvFileLifecycle):
    def __init__(self, store: EnvFileStore) -> None:
        super().__init__(store)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def on_run_end(
        self,
        run_id: str,
        repo_name: str,
        worktree_path: Path,
        success: bool,
        require_manifest: bool = False,
        terminal_effect_id: str | None = None,
    ) -> None:
        await super().on_run_end(
            run_id,
            repo_name,
            worktree_path,
            success,
            require_manifest=require_manifest,
            terminal_effect_id=terminal_effect_id,
        )
        self.entered.set()
        await self.release.wait()


@pytest.mark.asyncio
async def test_start_redelivery_finishes_env_injection_after_file_failure(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store = EnvFileStore(tmp_path / "env-store")
    async with create_session_factory(engine)() as session:
        service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
        await service.create_run(_run(worktree, source))
        with pytest.raises(IsADirectoryError):
            await service.apply_start_run("run-effects")
        assert (await service.get_run("run-effects")).status == RunStatus.DRAFT
        (source / ".env").rmdir()
        (source / ".env").write_text("TOKEN=one\n")
        result = await service.apply_start_run("run-effects")
        assert result.status == RunStatus.ACTIVE
        assert (worktree / ".env").read_text() == "TOKEN=one\n"
        assert len(store.load_manifest("run-effects").snapshots) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_start_retry_reuses_snapshot_created_before_injection_failure(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("TOKEN=original\n")
    worktree = tmp_path / "worktree"
    worktree.write_text("blocking file")
    store = EnvFileStore(tmp_path / "env-store")
    async with create_session_factory(engine)() as session:
        service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
        await service.create_run(_run(worktree, source))
        with pytest.raises(FileExistsError):
            await service.apply_start_run("run-effects")
        assert (await service.get_run("run-effects")).status == RunStatus.DRAFT
        assert [point.snapshot_id for point in store.load_manifest("run-effects").snapshots] == [
            "run_start"
        ]
        worktree.unlink()
        worktree.mkdir()
        (source / ".env").write_text("TOKEN=changed\n")
        result = await service.apply_start_run("run-effects")
        assert result.status == RunStatus.ACTIVE
        assert (worktree / ".env").read_text() == "TOKEN=original\n"
        assert len(store.load_manifest("run-effects").snapshots) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_terminal_redelivery_finishes_snapshot_after_file_failure(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("TOKEN=one\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store = EnvFileStore(tmp_path / "env-store")
    async with create_session_factory(engine)() as session:
        service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
        await service.create_run(_run(worktree, source))
        await service.apply_start_run("run-effects")
        (worktree / ".env").unlink()
        (worktree / ".env").mkdir()
        with pytest.raises(IsADirectoryError):
            await service.apply_fail_run("run-effects", "probe")
        assert (await service.get_run("run-effects")).status == RunStatus.ACTIVE
        (worktree / ".env").rmdir()
        (worktree / ".env").write_text("TOKEN=final\n")
        result = await service.apply_fail_run("run-effects", "probe")
        assert result.status == RunStatus.FAILED
        terminal = store.load_manifest("run-effects").snapshots[-1]
        assert terminal.terminal_effect_id is not None
        assert (store.snapshot_dir("run-effects", terminal.snapshot_id) / ".env").read_text() == (
            "TOKEN=final\n"
        )
        assert not (store.canonical_dir("proj-effects") / ".env").exists()
        assert len(store.load_manifest("run-effects").snapshots) == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_retry_after_run_end_snapshot_does_not_duplicate_it(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("TOKEN=one\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store = EnvFileStore(tmp_path / "env-store")
    factory = create_session_factory(engine)
    async with factory() as session:
        service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
        await service.create_run(_run(worktree, source, complete_ready=True))
        await service.apply_start_run("run-effects")
        (worktree / ".env").write_text("TOKEN=final\n")
        canonical_file = store.canonical_dir("proj-effects") / ".env"
        store.canonical_dir("proj-effects").parent.mkdir(parents=True)
        store.canonical_dir("proj-effects").write_text("blocking file")
        with pytest.raises(FileExistsError):
            await service.apply_complete_run("run-effects")
        assert (await service.get_run("run-effects")).status == RunStatus.ACTIVE
        first_manifest = store.load_manifest("run-effects")
        assert len(first_manifest.snapshots) == 2
        assert first_manifest.snapshots[-1].terminal_effect_id is not None
        first_effect_id = first_manifest.snapshots[-1].terminal_effect_id

    # Simulate process restart: reconstruct the store, lifecycle, session, and
    # service before redelivering the same uncommitted terminal operation.
    restarted_store = EnvFileStore(tmp_path / "env-store")
    restarted_lifecycle = EnvFileLifecycle(restarted_store)
    restarted_store.canonical_dir("proj-effects").unlink()
    async with factory() as restarted_session:
        restarted_service = WorkflowService(
            restarted_session,
            env_lifecycle=restarted_lifecycle,
        )
        result = await restarted_service.apply_complete_run("run-effects")
        assert result.status == RunStatus.COMPLETED
        assert canonical_file.read_text() == "TOKEN=final\n"
        restarted_manifest = restarted_store.load_manifest("run-effects")
        assert restarted_manifest.snapshots == first_manifest.snapshots
        assert restarted_manifest.snapshots[-1].terminal_effect_id == first_effect_id
    await engine.dispose()


@pytest.mark.asyncio
async def test_competing_terminal_action_cannot_repeat_effects(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("TOKEN=one\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store = EnvFileStore(tmp_path / "env-store")
    paused = _PausedRunEnd(store)
    factory = create_session_factory(engine)
    async with factory() as first_session, factory() as second_session:
        first = WorkflowService(first_session, env_lifecycle=paused)
        second = WorkflowService(second_session, env_lifecycle=EnvFileLifecycle(store))
        await first.create_run(_run(worktree, source, complete_ready=True))
        await first.apply_start_run("run-effects")
        completing = asyncio.create_task(first.apply_complete_run("run-effects"))
        await asyncio.wait_for(paused.entered.wait(), timeout=5)
        competing = asyncio.create_task(second.apply_fail_run("run-effects", "stale"))
        await asyncio.sleep(0.05)
        paused.release.set()
        assert (await asyncio.wait_for(completing, timeout=5)).status == RunStatus.COMPLETED
        with pytest.raises(InvalidTransitionError, match="stale run"):
            await asyncio.wait_for(competing, timeout=5)
        manifest = store.load_manifest("run-effects")
        assert len(manifest.snapshots) == 2
        assert manifest.snapshots[-1].terminal_effect_id is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_recovered_force_accept_promotes_new_terminal_episode_snapshot(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "runs.db"))
    await init_db(engine)
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("VALUE=source\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store = EnvFileStore(tmp_path / "env-store")
    async with create_session_factory(engine)() as session:
        service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
        run = _run(worktree, source)
        run.steps = [
            StepState(
                id="step-effects",
                config_id="S-01",
                tasks=[
                    TaskState(
                        id="task-effects",
                        config_id="T-01",
                        status=TaskStatus.PENDING,
                    )
                ],
            )
        ]
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.start_task(run.id, "task-effects")
        (worktree / ".env").write_text("VALUE=failed-attempt\n")
        await service.apply_fail_run(run.id, "first terminal episode")

        await service.recover_run(run.id, "task-effects", reset_branch=False)
        await service.apply_resume_run(run.id)
        (worktree / ".env").write_text("VALUE=repaired\n")
        await service.force_accept_task(run.id, "task-effects", "operator")

        assert (store.canonical_dir(run.repo_name) / ".env").read_text() == ("VALUE=repaired\n")
        terminal_points = [
            point
            for point in store.load_manifest(run.id).snapshots
            if point.terminal_effect_id is not None
        ]
        assert len(terminal_points) == 2
        assert terminal_points[0].terminal_effect_id != terminal_points[1].terminal_effect_id
    await engine.dispose()


def _run(worktree: Path, source: Path, *, complete_ready: bool = False) -> Run:
    now = datetime(2025, 1, 1, tzinfo=UTC)
    return Run(
        id="run-effects",
        execution_mode="legacy",
        repo_name="proj-effects",
        source_branch="main",
        routine_id="routine-effects",
        routine_source=RoutineSource.LOCAL,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        status=RunStatus.DRAFT,
        worktree_path=str(worktree),
        env_source_dir=str(source),
        env_file_specs=[EnvFileSpec(relative_path=".env", promote_on_success=True)],
        steps=(
            [StepState(id="step-effects", config_id="S-01", completed=True, skipped=True)]
            if complete_ready
            else []
        ),
        created_at=now,
        updated_at=now,
    )
