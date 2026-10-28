"""Registry dispatch and replay use supported graph metadata facts."""

from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    ProjectionRegistry,
    RunStateProjector,
    create_engine,
    create_session_factory,
    init_db,
    create_wired_event_store_v2,
)
from orchestrator.workflow import AgentOutputEvent, RunCreated, RunMetadataUpdated, WorkflowEvent


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    async with create_session_factory(engine)() as active:
        yield active
    await engine.dispose()


async def test_registry_dispatch_updates_checkpoint(session: AsyncSession) -> None:
    store = create_wired_event_store_v2(session, include_outbox=False)
    stored = await store.append(RunCreated(run_id="r", repo_name="repo"))
    await session.flush()
    assert (
        await session.scalar(text("SELECT last_position FROM projection_checkpoints"))
        == stored[-1].position
    )


async def test_rebuild_replays_metadata_without_changing_graph_lifecycle(
    session: AsyncSession,
) -> None:
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    events: list[WorkflowEvent] = [
        RunCreated(run_id="r", repo_name="repo"),
        RunMetadataUpdated(run_id="r", runner_config_delta={"model": "current"}),
    ]
    await registry.rebuild_all(events, session)
    assert await session.scalar(text("SELECT status FROM runs")) == "draft"
    assert (
        await session.scalar(text("SELECT json_extract(runner_config, '$.model') FROM runs"))
        == "current"
    )


async def test_output_event_does_not_fabricate_lifecycle_or_projection_checkpoint(
    session: AsyncSession,
) -> None:
    store = create_wired_event_store_v2(session, include_outbox=False)
    await store.append(AgentOutputEvent(run_id="r", node_id="node", lines=["output"]))
    assert await session.scalar(text("SELECT COUNT(*) FROM runs")) == 0
    assert await session.scalar(text("SELECT COUNT(*) FROM projection_checkpoints")) == 0
