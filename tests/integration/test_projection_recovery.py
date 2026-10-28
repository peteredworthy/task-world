"""Recover canonical current graph history and metadata from rotated journals."""

from pathlib import Path

import pytest
from sqlalchemy import text

from orchestrator.config import load_routine_from_path
from orchestrator.db import (
    ProjectionRegistry,
    RunRepository,
    RunStateProjector,
    bootstrap_from_jsonl,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import GraphController, GraphEventStore, seed_run
from orchestrator.workflow import RunCreated


@pytest.mark.graph_qualification
async def test_current_graph_recovery_replays_metadata_and_graph_authority(tmp_path: Path) -> None:
    source = create_engine(tmp_path / "orchestrator.db")
    await init_db(source)
    source_factory = create_session_factory(source)
    clock, ids = FakeClock(), SequentialIdGenerator()
    run_id = "04818168-f301-4f0b-b755-ed9c4badf901"
    try:
        async with source_factory() as session:
            await create_wired_event_store_v2(session).append(
                RunCreated(run_id=run_id, repo_name="repo")
            )
            await commit_with_event_outbox(session)
        seeded = await seed_run(
            source_factory,
            load_routine_from_path(Path("routines/demo-task.yaml")),
            run_id=run_id,
            clock=clock,
            id_gen=ids,
            journal_max_bytes=1,
        )
        controller = GraphController(
            source_factory, clock, ids, auto_dispatch=False, journal_max_bytes=1
        )
        await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        async with source_factory() as session:
            original = await GraphEventStore(session).read_run(run_id)
    finally:
        await source.dispose()
    recovered = create_engine(tmp_path / "recovered.db")
    try:
        await init_db(recovered)
        async with create_session_factory(recovered)() as session:
            registry = ProjectionRegistry()
            registry.register(RunStateProjector())
            await bootstrap_from_jsonl(
                session, tmp_path / ".orchestrator/state/history.jsonl", registry
            )
            await session.commit()
            restored = await GraphEventStore(session).read_run(run_id)
            assert restored == original
            assert (await RunRepository(session).get(run_id)).id == run_id
            assert await session.scalar(text("SELECT COUNT(*) FROM runs")) == 1
        await init_db(recovered)
    finally:
        await recovered.dispose()
