"""Graph-only projection rebuild behavior at the real CLI boundary."""

import asyncio
from pathlib import Path

from click.testing import CliRunner
from sqlalchemy import select

from orchestrator.cli import cli
from orchestrator.config import RoutineConfig
from orchestrator.db import (
    EventV2Model,
    RunModel,
    UnsupportedPersistenceFormatError,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import WorkflowService


def test_projection_rebuild_refuses_unsupported_events_before_clearing_runs(tmp_path: Path) -> None:
    db_path = tmp_path / "unsupported.db"

    async def prepare() -> None:
        engine = create_engine(db_path)
        try:
            await init_db(engine)
            async with create_session_factory(engine)() as session:
                routine = RoutineConfig(id="graph", name="Graph", steps=[])
                run = create_run_from_routine(routine, repo_name="preserved", source_branch="main")
                run.id = "preserved-graph-draft"
                await WorkflowService(session).create_run(run)
                session.add(
                    EventV2Model(
                        aggregate_id=run.id,
                        event_type="task_created",
                        payload='{"event_type":"task_created","run_id":"preserved-graph-draft"}',
                        timestamp="2026-10-27T00:00:00+00:00",
                        version=2,
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(prepare())
    result = CliRunner().invoke(cli, ["--db", str(db_path), "db", "rebuild-projections"])
    assert result.exit_code != 0
    assert isinstance(result.exception, UnsupportedPersistenceFormatError)
    assert "Clearing projection-owned tables" not in result.output

    async def inspect_unchanged() -> None:
        engine = create_engine(db_path)
        try:
            async with create_session_factory(engine)() as session:
                run = await session.get(RunModel, "preserved-graph-draft")
                assert run is not None
                assert run.repo_name == "preserved"
                assert run.status == "draft"
                events = list((await session.scalars(select(EventV2Model))).all())
                assert len(events) == 2
        finally:
            await engine.dispose()

    asyncio.run(inspect_unchanged())
