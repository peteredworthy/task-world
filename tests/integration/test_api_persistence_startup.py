"""Every serving mode validates recovery inputs before accepting requests."""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from orchestrator.api import create_app
from orchestrator.db import (
    RunModel,
    UnsupportedPersistenceFormatError,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
    resolve_default_journal_path,
)
from orchestrator.workflow import RunCreated


async def test_maintenance_startup_refuses_unsupported_journal(tmp_path: Path) -> None:
    db_path = tmp_path / "orchestrator.db"
    journal_path = resolve_default_journal_path(db_path)
    assert journal_path is not None
    journal_path.parent.mkdir(parents=True)
    journal_path.write_text("{}\n")
    app = create_app(
        db_path=str(db_path),
        routine_dirs=[],
        auth_disabled=True,
        spawn_agents=False,
        maintenance_mode=True,
    )
    try:
        with pytest.raises(UnsupportedPersistenceFormatError):
            async with app.router.lifespan_context(app):
                pass
    finally:
        await app.state.engine.dispose()


@pytest.mark.graph_qualification
async def test_startup_refuses_unsupported_materialized_metadata_after_valid_draft_serves(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "orchestrator.db"
    routine = {"id": "current", "name": "Current", "steps": []}
    engine = create_engine(db_path)
    sessions = create_session_factory(engine)
    try:
        await init_db(engine)
        async with sessions() as session:
            await create_wired_event_store_v2(session, include_outbox=False).append(
                RunCreated(run_id="current-draft", routine_embedded=routine)
            )
            await session.commit()

        # A current draft needs no initialized graph to be supported on restart.
        app = create_app(db_path=str(db_path), spawn_agents=False)
        try:
            async with app.router.lifespan_context(app):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    detail = await client.get("/api/runs/current-draft")
                    assert detail.status_code == 200, detail.text
                    assert detail.json()["status"] == "draft"
                    fleet = await client.get("/api/runs/fleet")
                    assert fleet.status_code == 200, fleet.text
                    assert [run["id"] for run in fleet.json()["runs"]] == ["current-draft"]
        finally:
            await app.state.engine.dispose()

        unsupported = {**routine, "execution_mode": "legacy"}
        async with sessions() as session:
            await session.execute(
                update(RunModel)
                .where(RunModel.id == "current-draft")
                .values(routine_embedded=unsupported)
            )
            await session.commit()

        # A valid canonical creation event must not conceal an unsupported row.
        app = create_app(db_path=str(db_path), spawn_agents=False)
        try:
            with pytest.raises(
                UnsupportedPersistenceFormatError, match="Unsupported materialized run metadata"
            ):
                async with app.router.lifespan_context(app):
                    pass
        finally:
            await app.state.engine.dispose()

        async with sessions() as session:
            assert await session.scalar(select(RunModel.routine_embedded)) == unsupported
    finally:
        await engine.dispose()


async def test_a_refused_startup_leaves_the_database_in_one_file(tmp_path: Path) -> None:
    """A leftover WAL would make a restore refuse the path that needs it."""
    db_path = tmp_path / "orchestrator.db"
    journal_path = resolve_default_journal_path(db_path)
    assert journal_path is not None
    journal_path.parent.mkdir(parents=True)
    journal_path.write_text("{}\n")
    app = create_app(db_path=str(db_path), spawn_agents=False)
    with pytest.raises(UnsupportedPersistenceFormatError):
        async with app.router.lifespan_context(app):
            pass
    assert [path.name for path in tmp_path.glob("orchestrator.db*")] == [db_path.name]
