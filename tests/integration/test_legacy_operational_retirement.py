"""Owner-approved retirement at the operational repository boundary."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from orchestrator.config import RunStatus
from orchestrator.db import (
    RETIRED_LEGACY_RUN_IDS,
    RunModel,
    RunRepository,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.state import RunNotFoundError


@pytest.mark.asyncio
async def test_exact_retired_legacy_is_hidden_but_audit_row_and_graph_collision_survive():
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    retired_id = "04818168-f301-4f0b-b755-ed9c4badf901"
    async with factory() as session:
        session.add(
            RunModel(
                id=retired_id,
                repo_name="audit",
                status="paused",
                execution_mode="legacy",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        session.add(
            RunModel(
                id="new-legacy",
                repo_name="audit",
                status="paused",
                execution_mode="legacy",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
        repository = RunRepository(session)
        with pytest.raises(RunNotFoundError):
            await repository.get(retired_id)
        assert [run.id for run in await repository.list_all()] == ["new-legacy"]
        retained = await session.scalar(select(RunModel).where(RunModel.id == retired_id))
        assert [run.id for run in await repository.list_by_repo("audit")] == ["new-legacy"]
        assert [run.id for run in await repository.list_by_status(RunStatus.PAUSED)] == [
            "new-legacy"
        ]
        assert [
            run.id for run in await repository.list_by_repo_and_status("audit", RunStatus.PAUSED)
        ] == ["new-legacy"]
        assert [
            run.id for run in await repository.list_liveness_records_by_status(RunStatus.PAUSED)
        ] == ["new-legacy"]
        assert [run.id for run in await repository.list_graph_liveness_records(limit=1)] == [
            "new-legacy"
        ]
        with pytest.raises(RunNotFoundError):
            await repository.lock_run_for_coordination(retired_id)
        assert len(RETIRED_LEGACY_RUN_IDS) == len(set(RETIRED_LEGACY_RUN_IDS)) == 58
        assert retired_id in RETIRED_LEGACY_RUN_IDS
        assert retained is not None
        retained.execution_mode = "graph"
        await session.commit()
        assert (await repository.get(retired_id)).execution_mode == "graph"
    await engine.dispose()
