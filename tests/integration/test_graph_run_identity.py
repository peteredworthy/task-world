"""Graph identities have uniform repository and fleet behavior."""

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from orchestrator.db import RunRepository, create_wired_event_store_v2
from orchestrator.workflow import RunCreated


@pytest.mark.graph_qualification
async def test_former_retirement_ids_are_ordinary_readable_graph_drafts(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_ids = [
        "04818168-f301-4f0b-b755-ed9c4badf901",
        "09ae96ca-0a20-44cf-9163-2b47fc13919c",
        "current-fleet-run",
    ]
    async with app.state.session_factory() as session:
        store = create_wired_event_store_v2(session, include_outbox=False)
        await store.append(
            [RunCreated(run_id=run_id, repo_name="uniform-identities") for run_id in run_ids]
        )
        await session.commit()
        repository = RunRepository(session)
        assert {run.id for run in await repository.list_all()} == set(run_ids)
        for run_id in run_ids:
            assert (await repository.get(run_id)).id == run_id

    first = await client.get("/api/runs/fleet", params={"limit": 1})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["fleet_count"] == body["total_count"] == 3
    assert body["has_more"] is True
    assert body["running_count"] == 0
    all_runs = await client.get("/api/runs/fleet", params={"limit": 10})
    assert all_runs.status_code == 200, all_runs.text
    assert {run["id"] for run in all_runs.json()["runs"]} == set(run_ids)
    for run in all_runs.json()["runs"]:
        detail = await client.get(f"/api/runs/{run['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == run["id"]
