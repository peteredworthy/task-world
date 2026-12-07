"""Startup Git cleanup must respect durable semantic workspace ownership."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError

from orchestrator.api import cleanup_startup_worktrees_once, create_app
from orchestrator.config import GlobalConfig, PathsConfig
from orchestrator.db import (
    EventV2Model,
    SqliteEventStore,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import GraphSemanticWorkspaceObserved


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("test repository\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init")


def _listed(repo: Path, checkout: Path) -> bool:
    return any(
        line.startswith("worktree ")
        and Path(line.removeprefix("worktree ")).resolve() == checkout.resolve()
        for line in _git(repo, "worktree", "list", "--porcelain").splitlines()
    )


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_lifespan_defers_prune_for_orphaned_semantic_owner_until_settled(
    tmp_path: Path,
) -> None:
    repos = tmp_path / "repos"
    repo = repos / "project"
    _init_repo(repo)
    database = tmp_path / "task-world.db"
    engine = create_engine(database)
    await init_db(engine)
    sessions = create_session_factory(engine)
    config = GlobalConfig(
        paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(tmp_path / "worktrees"))
    )

    try:
        with tempfile.TemporaryDirectory(prefix="orchestrator-submission-gate-") as root_name:
            root = Path(root_name)
            checkout = root / "snapshot"
            _git(repo, "worktree", "add", "--detach", str(checkout), "HEAD")
            shutil.rmtree(checkout)
            assert _listed(repo, checkout)

            # The owner deliberately has no live run row: canonical history
            # outlives run deletion and still governs startup Git cleanup.
            owner = GraphSemanticWorkspaceObserved(
                run_id="deleted-semantic-owner",
                node_id="semantic-node",
                execution_id="execution-1",
                lease_id="lease-1",
                lease_generation=1,
                ownership_id="owner-a",
                state="workspace_cleanup",
                workspace_root=str(root),
                checkout=str(checkout),
            )
            later_settled_owner = owner.model_copy(
                update={"ownership_id": "owner-b", "state": "workspace_settled"}
            )
            async with sessions() as session:
                await SqliteEventStore(session).append([owner, later_settled_owner])
                await session.commit()

            app = create_app(db_path=str(database), global_config=config, spawn_agents=False)
            try:
                async with app.router.lifespan_context(app):
                    assert _listed(repo, checkout)
            finally:
                await app.state.engine.dispose()

            async with sessions() as session:
                await SqliteEventStore(session).append(
                    owner.model_copy(update={"state": "workspace_settled"})
                )
                await session.commit()

            restarted = create_app(db_path=str(database), global_config=config, spawn_agents=False)
            try:
                async with restarted.router.lifespan_context(restarted):
                    assert not _listed(repo, checkout)
            finally:
                await restarted.state.engine.dispose()
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_startup_cleanup_does_not_prune_when_owner_history_cannot_be_read(
    tmp_path: Path,
) -> None:
    repos = tmp_path / "repos"
    repo = repos / "project"
    _init_repo(repo)
    engine = create_engine(tmp_path / "task-world.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    app = FastAPI()
    app.state.session_factory = sessions
    app.state.global_config = GlobalConfig(
        paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(tmp_path / "worktrees"))
    )
    try:
        with tempfile.TemporaryDirectory(prefix="orchestrator-submission-gate-") as root_name:
            checkout = Path(root_name) / "snapshot"
            _git(repo, "worktree", "add", "--detach", str(checkout), "HEAD")
            shutil.rmtree(checkout)
            assert _listed(repo, checkout)
            async with sessions() as session:
                session.add(
                    EventV2Model(
                        aggregate_id="unknown-owner",
                        event_type="graph_semantic_workspace_observed",
                        payload="{invalid-json",
                        timestamp="2026-01-01T00:00:00+00:00",
                        version=1,
                    )
                )
                await session.commit()

            with pytest.raises(OperationalError):
                await cleanup_startup_worktrees_once(app)
            assert _listed(repo, checkout)
    finally:
        await engine.dispose()
