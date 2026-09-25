"""Finalization precondition failures remain visible across restarts."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.db import (
    EventV2Model,
    RunModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import GraphRunFinalizer, WorkflowError
from tests.integration.test_graph_run_driver import (
    _create_graph_run,
    _init_repo,
    _routine,
)


@pytest.fixture
async def disposable_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "finalization.db")
    await init_db(engine)
    try:
        yield engine, create_session_factory(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_accepted_tree_has_durable_finalization_failure(
    disposable_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = disposable_db
    repo = tmp_path / "missing-accepted-tree"
    _init_repo(repo)
    await _create_graph_run(sessions, _routine(), run_id="missing-tree", repo=repo)

    with pytest.raises(WorkflowError, match="durable accepted tree"):
        await GraphRunFinalizer(sessions).ensure_receipt("missing-tree")
    with pytest.raises(WorkflowError, match="durable accepted tree"):
        await GraphRunFinalizer(sessions).ensure_receipt("missing-tree")

    async with sessions() as session:
        failures = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == "missing-tree",
                    EventV2Model.event_type == "run_worktree_commit_failed",
                )
            )
        ).all()
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_missing_worktree_path_has_durable_finalization_failure(
    disposable_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = disposable_db
    repo = tmp_path / "missing-worktree"
    _init_repo(repo)
    await _create_graph_run(sessions, _routine(), run_id="missing-worktree", repo=repo)
    async with sessions() as session:
        row = await session.get(RunModel, "missing-worktree")
        assert row is not None
        row.worktree_path = None
        await session.commit()

    with pytest.raises(WorkflowError, match="no worktree path"):
        await GraphRunFinalizer(sessions).ensure_receipt("missing-worktree")

    async with sessions() as session:
        failures = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == "missing-worktree",
                    EventV2Model.event_type == "run_worktree_commit_failed",
                )
            )
        ).all()
    assert len(failures) == 1
