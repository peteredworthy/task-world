"""Graph run metadata cannot store a second execution cursor or decision ledger."""

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from orchestrator.db import create_engine, init_db
from orchestrator.state import Run
from orchestrator.workflow import CreateRunCommand, RunCreated


@pytest.mark.parametrize(
    "removed",
    [{"current_step_index": 2}, {"transition_tracker": {"counts": {"S-02->S-01": 2}}}],
)
@pytest.mark.parametrize("boundary", ["run", "event", "command"])
def test_graph_creation_rejects_legacy_execution_state(
    boundary: str, removed: dict[str, object]
) -> None:
    payload: dict[str, object] = {"repo_name": "graph", **removed}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        if boundary == "run":
            Run.model_validate(payload)
        elif boundary == "event":
            RunCreated.model_validate({"run_id": "graph", **payload})
        else:
            CreateRunCommand.model_validate(
                {"run_id": "graph", "routine_id": "routine", "project_path": "/tmp", **payload}
            )


async def test_fresh_graph_schema_has_no_legacy_execution_state() -> None:
    engine = create_engine(":memory:")
    try:
        await init_db(engine)
        async with engine.connect() as connection:
            columns = {
                row[1] for row in (await connection.execute(text("PRAGMA table_info(runs)"))).all()
            }
        assert "current_step_index" not in columns
        assert "transition_tracker" not in columns
    finally:
        await engine.dispose()
