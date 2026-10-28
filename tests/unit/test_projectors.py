"""Current metadata projection preserves graph lifecycle ownership."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    RunModel,
    RunStateProjector,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import (
    AgentChangedEvent,
    RunCreated,
    RunDeleted,
    RunMetadataUpdated,
    RunWorktreeUpdated,
)


@pytest.fixture
async def session():
    engine = create_engine(":memory:")
    await init_db(engine)
    async with create_session_factory(engine)() as active:
        yield active
    await engine.dispose()


async def test_run_metadata_rebuild_preserves_creation_worktree_and_selected_runner(session):
    now = datetime(2026, 10, 27, tzinfo=UTC)
    events = [
        RunCreated(run_id="r", repo_name="repo", timestamp=now, runner_type="cli_subprocess"),
        RunWorktreeUpdated(
            run_id="r", worktree_path="/tmp/run-r", source_branch_sha="source", timestamp=now
        ),
        RunMetadataUpdated(run_id="r", runner_config_delta={"model": "selected"}, timestamp=now),
        AgentChangedEvent(
            run_id="r",
            new_agent=AgentRunnerType.CODEX_SERVER,
            new_agent_runner_config={"model": "replacement"},
            timestamp=now,
        ),
    ]
    projector = RunStateProjector()
    await projector.rebuild(events, session)
    row = await session.scalar(select(RunModel).where(RunModel.id == "r"))
    assert row is not None
    assert row.status == "draft"
    assert row.worktree_path == "/tmp/run-r"
    assert row.source_branch_sha == "source"
    assert row.runner_type == "codex_server"
    assert row.runner_config == {"model": "replacement"}


async def test_deleted_run_stays_deleted_after_metadata_replay(session):
    projector = RunStateProjector()
    await projector.rebuild(
        [
            RunCreated(run_id="deleted", repo_name="repo"),
            RunDeleted(run_id="deleted"),
            RunCreated(run_id="survivor", repo_name="repo"),
        ],
        session,
    )
    assert (await session.scalars(select(RunModel.id))).all() == ["survivor"]
