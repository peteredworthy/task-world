import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile
import orchestrator
from orchestrator.config import AgentRunnerType, RoutineSource, RunStatus
from orchestrator.config.models import EnvFileSpec
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.envfiles import EnvFileLifecycle, EnvFileStore
from orchestrator.state.models import Run, StepState, TaskState
from orchestrator.workflow import WorkflowService


async def main():
    with tempfile.TemporaryDirectory(prefix="transition-terminal-compare-") as directory:
        root = Path(directory)
        engine = create_engine(str(root / "runs.db"))
        await init_db(engine)
        source = root / "source"
        source.mkdir()
        (source / ".env").write_text("VALUE=source\n")
        worktree = root / "worktree"
        worktree.mkdir()
        store = EnvFileStore(root / "env-store")
        factory = create_session_factory(engine)
        now = datetime(2025, 1, 1, tzinfo=UTC)
        run = Run(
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
            steps=[
                StepState(
                    id="step-effects",
                    config_id="S-01",
                    tasks=[TaskState(id="task-effects", config_id="T-01")],
                )
            ],
            created_at=now,
            updated_at=now,
        )
        async with factory() as session:
            service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(store))
            await service.create_run(run)
            await service.apply_start_run(run.id)
            await service.start_task(run.id, "task-effects")
            (worktree / ".env").write_text("VALUE=obsolete\n")
            store.canonical_dir(run.repo_name).parent.mkdir(parents=True)
            store.canonical_dir(run.repo_name).write_text("blocking file")
            try:
                await service.force_accept_task(run.id, "task-effects", "operator")
            except FileExistsError:
                pass
            else:
                raise AssertionError("Expected promotion failure")
        restarted_store = EnvFileStore(root / "env-store")
        restarted_store.canonical_dir("proj-effects").unlink()
        async with factory() as session:
            service = WorkflowService(session, env_lifecycle=EnvFileLifecycle(restarted_store))
            await service.apply_stop_run(run.id)
            await service.apply_pause_run(run.id, reason="recover obsolete effect")
            await service.recover_run(run.id, "task-effects", reset_branch=False)
            await service.apply_resume_run(run.id)
            (worktree / ".env").write_text("VALUE=repaired\n")
            await service.force_accept_task(run.id, "task-effects", "operator")
        print(
            json.dumps(
                {
                    "source": orchestrator.__file__,
                    "canonical_env": (
                        restarted_store.canonical_dir("proj-effects") / ".env"
                    ).read_text(),
                    "snapshot_count": len(restarted_store.load_manifest(run.id).snapshots),
                }
            )
        )
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
