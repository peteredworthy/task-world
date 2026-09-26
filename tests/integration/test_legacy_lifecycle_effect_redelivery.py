"""Legacy lifecycle effects survive a failed delivery using real SQLite and files."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestrator.config import AgentRunnerType, RoutineSource, RunStatus
from orchestrator.config.models import EnvFileSpec
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.envfiles import EnvFileLifecycle, EnvFileStore
from orchestrator.state.models import Run, StepState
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
    ) -> None:
        await super().on_run_end(
            run_id, repo_name, worktree_path, success, require_manifest=require_manifest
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
        assert (
            store.snapshot_dir("run-effects", "run_end") / ".env"
        ).read_text() == "TOKEN=final\n"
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
    async with create_session_factory(engine)() as session:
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
        assert [point.snapshot_id for point in store.load_manifest("run-effects").snapshots] == [
            "run_start",
            "run_end",
        ]
        store.canonical_dir("proj-effects").unlink()
        result = await service.apply_complete_run("run-effects")
        assert result.status == RunStatus.COMPLETED
        assert canonical_file.read_text() == "TOKEN=final\n"
        assert [point.snapshot_id for point in store.load_manifest("run-effects").snapshots] == [
            "run_start",
            "run_end",
        ]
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
        assert [point.snapshot_id for point in store.load_manifest("run-effects").snapshots] == [
            "run_start",
            "run_end",
        ]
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
