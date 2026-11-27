"""Evaluation authority is required before preparing or reusing a checkout."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
from pathlib import Path
import subprocess
import threading
from typing import Any

import pytest
from sqlalchemy import select

from orchestrator.config import GlobalConfig, RoutineConfig
from orchestrator.db import (
    EventV2Model,
    RunRepository,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph_runtime import GraphWorktreePreparer
from orchestrator.git import WorktreeManager
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import PersistentEventEmitter, WorkflowService


def _stop_after_worktree_path_commit(root: str, run_id: str, ready: Any) -> None:
    async def prepare() -> None:
        root_path = Path(root)
        config = GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(root_path / "repos"),
                    "worktrees_dir": str(root_path / "runs"),
                },
                "routines": {"dirs": [str(root_path / "routine")]},
            }
        )
        engine = create_engine(root_path / "state.db")
        sessions = create_session_factory(engine)

        class StopAfterCommit(WorkflowService):
            async def set_worktree_path(
                self, run_id: str, worktree_path: str, source_branch_sha: str | None = None
            ) -> Any:
                result = await super().set_worktree_path(run_id, worktree_path, source_branch_sha)
                ready.set()
                await asyncio.Event().wait()
                return result

        async def create_service(session: Any) -> StopAfterCommit:
            store = create_wired_event_store_v2(session)
            return StopAfterCommit(
                session=session,
                repo=RunRepository(session),
                event_store_v2=store,
                event_emitter=PersistentEventEmitter(store),
                global_config=config,
            )

        await GraphWorktreePreparer(sessions, create_service, config).prepare(run_id)

    asyncio.run(prepare())


def _stop_after_manager_creation(root: str, run_id: str, ready: Any) -> None:
    async def prepare() -> None:
        root_path = Path(root)
        config = GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(root_path / "repos"),
                    "worktrees_dir": str(root_path / "runs"),
                }
            }
        )
        engine = create_engine(root_path / "state.db")
        sessions = create_session_factory(engine)

        class StopAfterCreate(WorktreeManager):
            def ensure_exists(self, *args: Any, **kwargs: Any) -> Any:
                info = super().ensure_exists(*args, **kwargs)
                ready.set()
                threading.Event().wait()
                return info

        async def create_service(session: Any) -> WorkflowService:
            store = create_wired_event_store_v2(session)
            return WorkflowService(
                session=session,
                repo=RunRepository(session),
                event_store_v2=store,
                event_emitter=PersistentEventEmitter(store),
                global_config=config,
            )

        await GraphWorktreePreparer(
            sessions, create_service, config, worktree_manager_factory=StopAfterCreate
        ).prepare(run_id)

    asyncio.run(prepare())


@pytest.mark.graph_qualification
async def test_process_death_after_path_commit_preserves_routine_files(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "ordinary"
    _init_repo(repo)
    routine_dir = tmp_path / "routine"
    routine_dir.mkdir()
    (routine_dir / "setup.txt").write_text("must be copied\n")
    (routine_dir / "routine.yaml").write_text("id: routine\nname: Routine\nsteps: []\n")
    config = GlobalConfig.model_validate(
        {
            "paths": {"repos_dir": str(repo.parent), "worktrees_dir": str(tmp_path / "runs")},
            "routines": {"dirs": [str(routine_dir)]},
        }
    )
    engine = create_engine(tmp_path / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)

    async def create_service(session: Any) -> WorkflowService:
        store = create_wired_event_store_v2(session)
        return WorkflowService(
            session=session,
            repo=RunRepository(session),
            event_store_v2=store,
            event_emitter=PersistentEventEmitter(store),
            global_config=config,
        )

    routine = RoutineConfig.model_validate({"id": "routine", "name": "Routine", "steps": []})
    run = create_run_from_routine(routine=routine, repo_name="ordinary", source_branch="main")
    run.routine_source_dir = str(routine_dir)
    async with sessions() as session:
        await (await create_service(session)).create_run(run)
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    process = context.Process(
        target=_stop_after_worktree_path_commit, args=(str(tmp_path), run.id, ready)
    )
    process.start()
    try:
        assert await asyncio.to_thread(ready.wait, 20)
    finally:
        process.terminate()
        await asyncio.to_thread(process.join, 10)
    try:
        assert process.exitcode is not None and process.exitcode != 0
        assert await GraphWorktreePreparer(sessions, create_service, config).prepare(run.id)
        async with sessions() as session:
            persisted = await (await create_service(session)).get_run(run.id)
        assert persisted.worktree_path is not None
        copied = Path(persisted.worktree_path) / ".orchestrator/routine-files/setup.txt"
        assert copied.read_text() == "must be copied\n"
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.slow
@pytest.mark.xdist_group("decision_v1_joined_run")
@pytest.mark.timeout(300)
async def test_frozen_preparation_recovers_process_death_without_granting_reused_checkouts(
    tmp_path: Path, decision_v1_joined_run: Any
) -> None:
    from datetime import UTC, datetime

    from httpx import ASGITransport, AsyncClient

    from orchestrator.api import create_app
    from orchestrator.db import ReliablePlanQualificationModel
    from orchestrator.graph import canonical_decision_v1_reliable_plan_scenario_manifest
    from orchestrator.graph_runtime import (
        EvaluationAdmissionError,
        prepare_frozen_evaluation_repository,
        qualify_reliable_plan_joined_run,
        validate_bound_evaluation_worktree,
    )
    from orchestrator.runners import seed_default_agents
    from tests.qualification_selection import validated_joined_evidence

    config = GlobalConfig.model_validate(
        {"paths": {"repos_dir": str(tmp_path / "repos"), "worktrees_dir": str(tmp_path / "runs")}}
    )
    app = create_app(db_path=str(tmp_path / "state.db"), routine_dirs=[], global_config=config)
    app.state.codex_models_fn = lambda: ["gpt-5.6-sol", "gpt-5.6-luna"]

    async def qualify(manifest: Any, *, root: Path) -> Any:
        assert manifest == canonical_decision_v1_reliable_plan_scenario_manifest()
        return await qualify_reliable_plan_joined_run(
            manifest, validated_joined_evidence(decision_v1_joined_run), root=root
        )

    app.state.reliable_plan_qualifier = qualify
    await init_db(app.state.engine)
    async with app.state.session_factory() as session:
        await seed_default_agents(session)
        await session.commit()

    async def stop_child(target: Any, run_id: str) -> None:
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        process = context.Process(target=target, args=(str(tmp_path), run_id, ready))
        process.start()
        try:
            assert await asyncio.to_thread(ready.wait, 25)
        finally:
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert process.exitcode is not None and process.exitcode != 0

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://frozen"
        ) as client:
            card = (await client.get("/api/runs/reliable-plan-evaluation/manifest")).json()
            for case in card["fixtures"]:
                prepare_frozen_evaluation_repository(
                    tmp_path / "repos" / case["case_id"], case["case_id"]
                )

            async def new_run() -> str:
                preflight = await client.post(
                    "/api/runs/reliable-plan-evaluation/preflight",
                    json={
                        "card_sha256": card["card_sha256"],
                        "selected_runner_type": "codex_server",
                        "cases": [
                            {
                                "case_id": case["case_id"],
                                "repo_name": case["case_id"],
                                "branch": "main",
                            }
                            for case in card["fixtures"]
                        ],
                    },
                )
                assert preflight.status_code == 201, preflight.text
                case = next(
                    item
                    for item in preflight.json()["case_requests"]
                    if item["case_id"] == "single-batch"
                )
                created = await client.post("/api/runs", json=case["create_request"])
                assert created.status_code == 201, created.text
                return str(created.json()["id"])

            # A genuine manager-created tree died before any authority receipt.
            interrupted = await new_run()
            await stop_child(_stop_after_manager_creation, interrupted)
            async with app.state.session_factory() as session:
                assert (
                    await session.get(ReliablePlanQualificationModel, "rpe_prepared_" + interrupted)
                    is None
                )
            assert await app.state.graph_worktree_preparer.prepare(interrupted)
            async with app.state.session_factory() as session:
                receipt = await session.get(
                    ReliablePlanQualificationModel, "rpe_prepared_" + interrupted
                )
                assert receipt is not None
                interrupted_path = Path(receipt.facts["worktree_path"])
                assert await validate_bound_evaluation_worktree(
                    session,
                    run_id=interrupted,
                    worktree_path=interrupted_path,
                    now=datetime.now(UTC),
                )

            # Crash after the receipt/path commit must preserve the same tree.
            committed = await new_run()
            await stop_child(_stop_after_worktree_path_commit, committed)
            async with app.state.session_factory() as session:
                receipt = await session.get(
                    ReliablePlanQualificationModel, "rpe_prepared_" + committed
                )
                assert receipt is not None
                committed_path = Path(receipt.facts["worktree_path"])
            gitdir = Path((committed_path / ".git").read_text().removeprefix("gitdir: ").strip())
            protected = gitdir / "orchestrator-preserve-test"
            protected.write_text("existing checkout data")
            before = (committed_path / ".worktree-manifest.json").read_bytes()
            assert await app.state.graph_worktree_preparer.prepare(committed)
            assert protected.read_text() == "existing checkout data"
            assert (committed_path / ".worktree-manifest.json").read_bytes() == before
            async with app.state.session_factory() as session:
                with pytest.raises(EvaluationAdmissionError):
                    await validate_bound_evaluation_worktree(
                        session,
                        run_id=committed,
                        worktree_path=interrupted_path,
                        now=datetime.now(UTC),
                    )

            # An arbitrary reused checkout, even with metadata stripped, must
            # not acquire the fresh-creation receipt for a different run.
            forged = await new_run()
            manager = WorktreeManager(tmp_path / "repos" / "single-batch", tmp_path / "runs")
            reused = await asyncio.to_thread(manager.ensure_exists, forged)
            (reused.path / ".worktree-manifest.json").unlink()
            (reused.path / ".claude" / "settings.local.json").unlink()
            (reused.path / ".claude").rmdir()
            assert not await app.state.graph_worktree_preparer.prepare(forged)
            async with app.state.session_factory() as session:
                assert (
                    await session.get(ReliablePlanQualificationModel, "rpe_prepared_" + forged)
                    is None
                )
                with pytest.raises(EvaluationAdmissionError):
                    await validate_bound_evaluation_worktree(
                        session, run_id=forged, worktree_path=committed_path, now=datetime.now(UTC)
                    )
    finally:
        await app.state.engine.dispose()


def _init_repo(repo_path: Path) -> None:
    repo_path.mkdir(parents=True)
    for args in (
        ["init", "-b", "main"],
        ["config", "user.name", "Qualification test"],
        ["config", "user.email", "qualification@example.com"],
        ["commit", "--allow-empty", "-m", "Frozen baseline"],
    ):
        subprocess.run(["git", *args], cwd=repo_path, check=True, capture_output=True)


@pytest.mark.graph_qualification
async def test_preparation_refuses_unissued_evaluation_before_reusing_checkout(
    tmp_path: Path,
) -> None:
    repo_path = tmp_path / "repos" / "evaluation"
    _init_repo(repo_path)
    config = GlobalConfig.model_validate(
        {"paths": {"repos_dir": str(repo_path.parent), "worktrees_dir": str(tmp_path / "runs")}}
    )
    engine = create_engine(tmp_path / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)

    async def create_service(session):
        event_store = create_wired_event_store_v2(session)
        return WorkflowService(
            session=session,
            repo=RunRepository(session),
            event_store_v2=event_store,
            event_emitter=PersistentEventEmitter(event_store),
            global_config=config,
        )

    routine = RoutineConfig.model_validate(
        {
            "id": "qualification",
            "name": "Qualification",
            "steps": [
                {
                    "id": "step",
                    "title": "Implement",
                    "tasks": [
                        {
                            "id": "task",
                            "title": "Implement",
                            "task_context": "Produce the exact required file.",
                            "requirements": [{"id": "R1", "desc": "Correct output."}],
                        }
                    ],
                }
            ],
        }
    )
    try:
        run = create_run_from_routine(routine=routine, repo_name="evaluation", source_branch="main")
        run.config = {
            "_reliable_plan_evaluation": {
                "reference": "rpe_case_" + "a" * 40,
                "batch_reference": "rpe_batch_" + "b" * 40,
                "case_id": "single-batch",
                "authority_sha256": "sha256:" + "0" * 64,
            }
        }
        run.worktree_path = str(repo_path)
        async with sessions() as session:
            service = await create_service(session)
            await service.create_run(run)

        prepared = await GraphWorktreePreparer(sessions, create_service, config).prepare(run.id)

        assert prepared is False, "an unissued evaluation capability must not prepare a runner"
        async with sessions() as session:
            events = list(
                (
                    await session.scalars(
                        select(EventV2Model).where(
                            EventV2Model.aggregate_id == run.id,
                            EventV2Model.event_type == "run_worktree_creation_failed",
                        )
                    )
                ).all()
            )
        assert events, "the public preparation boundary must retain the refusal cause"
        assert "evaluation" in json.loads(events[-1].payload)["error"].lower()
        assert not (tmp_path / "runs").exists()
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
def test_preparation_distinguishes_new_metadata_from_a_reused_checkout(tmp_path: Path) -> None:
    repo_path = tmp_path / "source"
    _init_repo(repo_path)
    manager = WorktreeManager(repo_path, tmp_path / "runs")

    created = manager.ensure_exists("frozen-case")
    reused = manager.ensure_exists("frozen-case", worktree_path=str(created.path))

    assert created.created is True, "only a new checkout can attest server-generated metadata"
    assert reused.created is False, "reuse must validate the original preparation receipt"
    assert reused.path == created.path


async def _assert_concurrent_preparation_waits_for_durable_worktree_readback(
    tmp_path: Path,
    pause_after_commit: bool,
) -> None:
    repo_path = tmp_path / "repos" / "same-run"
    _init_repo(repo_path)
    config = GlobalConfig.model_validate(
        {"paths": {"repos_dir": str(repo_path.parent), "worktrees_dir": str(tmp_path / "runs")}}
    )
    engine = create_engine(tmp_path / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    first_ready = asyncio.Event()
    release = asyncio.Event()
    second_update = asyncio.Event()

    class PausedService(WorkflowService):
        async def set_worktree_path(
            self, run_id: str, worktree_path: str, source_branch_sha: str | None = None
        ) -> Any:
            if not first_ready.is_set():
                if pause_after_commit:
                    result = await super().set_worktree_path(
                        run_id, worktree_path, source_branch_sha
                    )
                    first_ready.set()
                    await release.wait()
                    return result
                first_ready.set()
                await release.wait()
            else:
                second_update.set()
            return await super().set_worktree_path(run_id, worktree_path, source_branch_sha)

    async def create_service(session: Any) -> PausedService:
        event_store = create_wired_event_store_v2(session)
        return PausedService(
            session=session,
            repo=RunRepository(session),
            event_store_v2=event_store,
            event_emitter=PersistentEventEmitter(event_store),
            global_config=config,
        )

    routine = RoutineConfig.model_validate(
        {"id": "qualification", "name": "Qualification", "steps": []}
    )
    run = create_run_from_routine(routine=routine, repo_name="same-run", source_branch="main")
    async with sessions() as session:
        await (await create_service(session)).create_run(run)
    first = asyncio.create_task(
        GraphWorktreePreparer(sessions, create_service, config).prepare(run.id)
    )
    second: asyncio.Task[bool] | None = None
    try:
        await asyncio.wait_for(first_ready.wait(), timeout=30)
        second = asyncio.create_task(
            GraphWorktreePreparer(sessions, create_service, config).prepare(run.id)
        )
        try:
            await asyncio.wait_for(asyncio.shield(second), timeout=1)
        except TimeoutError:
            pass
        assert not second_update.is_set() and not second.done(), (
            "concurrent preparation escaped before durable readback and final setup"
        )
        release.set()
        assert await asyncio.wait_for(first, timeout=30)
        assert await asyncio.wait_for(second, timeout=30)
        async with sessions() as session:
            persisted = await (await create_service(session)).get_run(run.id)
            updates = list(
                (
                    await session.scalars(
                        select(EventV2Model).where(
                            EventV2Model.aggregate_id == run.id,
                            EventV2Model.event_type == "run_worktree_updated",
                        )
                    )
                ).all()
            )
        assert persisted.worktree_path is not None
        assert (Path(persisted.worktree_path) / ".worktree-manifest.json").is_file()
        assert len(updates) == 1
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_concurrent_preparation_waits_before_path_commit(tmp_path: Path) -> None:
    await _assert_concurrent_preparation_waits_for_durable_worktree_readback(tmp_path, False)


@pytest.mark.graph_qualification
async def test_concurrent_preparation_waits_after_path_commit(tmp_path: Path) -> None:
    await _assert_concurrent_preparation_waits_for_durable_worktree_readback(tmp_path, True)
