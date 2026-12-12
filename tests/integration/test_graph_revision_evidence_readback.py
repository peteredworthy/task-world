"""An exhausted task with broken evidence stays visible to its operator."""

from pathlib import Path
from typing import Any

from httpx import AsyncClient
import pytest

from orchestrator.graph_runtime import GraphEventStore
from orchestrator.state import create_run_from_routine
from tests.run_metadata_fixtures import persist_run_fixture
from tests.unit.test_graph_decisions import _exhausted_without_judgment, _planner_routine


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_missing_judgment_remains_identifiable_in_pending_actions(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _, _, _, app = _shared_app_fixture
    routine = _planner_routine(interaction="decision-v1")
    run = create_run_from_routine(routine, repo_name="revision-evidence", source_branch="main")
    run.id = "decision-run"
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    events, judgment_id = _exhausted_without_judgment()
    async with app.state.session_factory() as session:
        await persist_run_fixture(session, run)
        await GraphEventStore(session).append_events(run.id, 0, events)
        await session.commit()
    async with app.state.session_factory() as session:
        snapshot = await GraphEventStore(session).read_current_projection_snapshot(run.id)
        assert snapshot is not None
        (unit,) = snapshot.decisions["exhausted_units"]
        (blocker,) = unit["findings"]
        assert judgment_id in blocker and "unavailable" in blocker
        assert "Meets the expected minimum" not in blocker
    pending = await client.get(f"/api/runs/{run.id}/pending-actions")
    assert pending.status_code == 200, pending.text
    action = next(item for item in pending.json() if item["action_type"] == "task_unit_exhausted")
    assert action["details"]["findings"] == [blocker]
