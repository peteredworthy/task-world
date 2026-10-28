"""History availability and bounded summaries remain truthful without legacy rows."""

from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update

from orchestrator.db import EventV2Model, GraphProjectionSnapshotModel, RunModel
from orchestrator.graph_runtime import graph_aggregate_id
from tests.integration.test_run_evidence_digest_api import _save_run, _seed_graph_run

pytestmark = pytest.mark.graph_qualification


async def test_graph_history_distinguishes_draft_from_unavailable_history_and_validates_bounds(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-history-empty-{uuid4().hex[:8]}"
    await _save_run(app.state.session_factory, run_id)
    draft = await client.get(f"/api/runs/{run_id}/trace")
    assert draft.status_code == 200
    assert draft.json()["availability"] == "available"
    assert draft.json()["executions"] == []
    initialized_run_id = f"graph-history-erased-{uuid4().hex[:8]}"
    await _seed_graph_run(app, initialized_run_id)
    async with app.state.session_factory() as session:
        await session.execute(
            delete(EventV2Model).where(
                EventV2Model.aggregate_id == graph_aggregate_id(initialized_run_id)
            )
        )
        await session.commit()
    missing = await client.get(f"/api/runs/{initialized_run_id}/trace")
    assert missing.status_code == 503, missing.text
    assert missing.json()["detail"]["code"] == "graph_read_model_unavailable"
    for query in ("limit=0", "limit=101", "before=0", "before=-1"):
        assert (await client.get(f"/api/runs/{run_id}/trace?{query}")).status_code == 422
    assert (await client.get("/api/runs/nonexistent-history/trace")).status_code == 404


async def test_detail_and_digest_refuse_incomplete_task_summary_counts(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-history-bounds-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(GraphProjectionSnapshotModel, run_id)
        assert row is not None
        contract = row.decisions["_graph_read_contract"]
        collections = contract["collections"]
        # A bounded owner can retain fewer task states than the full graph.
        row.decisions = {
            **row.decisions,
            "_graph_read_contract": {
                **contract,
                "collections": {
                    **collections,
                    "task_states": {**collections["task_states"], "truncated": True},
                },
            },
        }
        await session.commit()
    detail = (await client.get(f"/api/runs/{run_id}")).json()
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert detail["graph_step_summary_available"] is False
    assert detail["steps"] == []
    summary = digest["run_summary"]
    assert summary["structure_available"] is False
    assert summary["step_count"] is None
    assert summary["task_count"] is None
    assert summary["current_step_index"] is None
    assert summary["task_status_counts"] is None


async def test_current_run_aggregate_timing_survives_missing_model_usage(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-history-timing-{uuid4().hex[:8]}"
    await _save_run(app.state.session_factory, run_id)
    async with app.state.session_factory() as session:
        await session.execute(
            update(RunModel)
            .where(RunModel.id == run_id)
            .values(
                total_duration_ms=741,
                total_num_actions=7,
                token_usage_by_model=[],
            )
        )
        await session.commit()
    detail = (await client.get(f"/api/runs/{run_id}")).json()
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    for metrics in (detail, digest["metrics"]):
        assert metrics["total_duration_ms"] == 741
        assert metrics["total_num_actions"] == 7
        assert metrics["estimated_cost_usd"] is None
    assert detail["cost_disclaimer"] == "Cost unavailable: no per-model usage was recorded."
