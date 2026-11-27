"""Recorded case and batch readback share durable receipt integrity checks."""

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from orchestrator.api import create_app, get_evaluation_clock
from orchestrator.config import GlobalConfig
from orchestrator.db import EventV2Model, ReliablePlanQualificationModel, init_db
from orchestrator.graph_runtime import FrozenEvaluationProbeResult


pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification, pytest.mark.timeout(900)]


async def assert_receipt_integrity(probe: Path, tmp_path: Path) -> None:
    """Both public readers reject incoherent persisted verdicts in a copied database."""
    database = tmp_path / "probe.db"
    shutil.copy2(probe / "probe.db", database)
    batch = json.loads((probe / "prepared-bundle.json").read_text())["batch"]
    clock = datetime.fromisoformat(batch["issued_at"]) + timedelta(seconds=1)
    app = create_app(
        db_path=str(database),
        routine_dirs=[],
        global_config=GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(probe / "repos"),
                    "worktrees_dir": str(probe / "worktrees"),
                }
            }
        ),
    )
    app.dependency_overrides[get_evaluation_clock] = lambda: lambda: clock
    await init_db(app.state.engine)
    try:
        case = batch["cases"][0]
        async with app.state.session_factory() as session:
            row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
            )
            assert row is not None
            original = row.facts
            run_id = original["run_id"]
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://receipt"
        ) as client:
            case_url = f"/api/runs/reliable-plan-evaluation/results/{run_id}"
            batch_url = f"/api/runs/reliable-plan-evaluation/batches/{batch['reference']}/results"
            assert (await client.get(case_url)).status_code == 200
            assert (await client.get(batch_url)).status_code == 200
            for change in ({"case_id": "correction"}, {"accepted_tree_sha": "bad-tree"}):
                async with app.state.session_factory() as session:
                    row = await session.get(
                        ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
                    )
                    assert row is not None
                    row.facts = {**original, "verdict": {**original["verdict"], **change}}
                    await session.commit()
                case_response = await client.get(case_url)
                batch_response = await client.get(batch_url)
                assert case_response.status_code == 422, case_response.text
                assert batch_response.status_code == 422, batch_response.text
            # Preserve historical receipt bytes in both readers. Its observation
            # boundary may be unknown, but that must not alter readback.
            async with app.state.session_factory() as session:
                row = await session.get(
                    ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
                )
                assert row is not None
                legacy = {
                    key: value
                    for key, value in original.items()
                    if key != "runtime_observation_position"
                }
                row.facts = legacy
                observation = await session.scalar(
                    select(EventV2Model)
                    .where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "graph_runner_runtime_observed",
                    )
                    .order_by(EventV2Model.position.desc())
                    .limit(1)
                )
                assert observation is not None
                head = observation.position
                await session.commit()
            legacy_batch = await client.get(batch_url)
            assert legacy_batch.status_code == 200, legacy_batch.text
            assert legacy_batch.json()["cases"][0]["recorded_verdict"] == legacy
            assert (await client.get(case_url)).json() == legacy["verdict"]

            # An explicitly bound observation head remains passing until a new
            # observation appears, and batch status follows the same boundary.
            async with app.state.session_factory() as session:
                row = await session.get(
                    ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
                )
                assert row is not None
                row.facts = {**legacy, "runtime_observation_position": head}
                await session.commit()
            before = await client.get(batch_url)
            assert before.status_code == 200, before.text
            assert before.json()["cases"][0]["status"] == "passed"
            async with app.state.session_factory() as session:
                version = await session.scalar(
                    select(func.max(EventV2Model.version)).where(
                        EventV2Model.aggregate_id == run_id
                    )
                )
                session.add(
                    EventV2Model(
                        aggregate_id=run_id,
                        event_type=observation.event_type,
                        payload=observation.payload,
                        timestamp=observation.timestamp,
                        version=(version or 0) + 1,
                    )
                )
                await session.commit()
            after = await client.get(batch_url)
            assert after.status_code == 200, after.text
            assert after.json()["cases"][0]["status"] == "failed"
            assert (await client.get(case_url)).json() == legacy["verdict"]

            # A historical receipt is safely retryable when the graph head
            # proves every remaining observation predates recording.
            async with app.state.session_factory() as session:
                row = await session.get(
                    ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
                )
                assert row is not None
                row.facts = legacy
                graph_head = await session.scalar(
                    select(func.max(EventV2Model.position)).where(
                        EventV2Model.aggregate_id == "graph:" + run_id
                    )
                )
                assert graph_head is not None
                await session.execute(
                    delete(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "graph_runner_runtime_observed",
                        EventV2Model.position > graph_head,
                    )
                )
                version = await session.scalar(
                    select(func.max(EventV2Model.version)).where(
                        EventV2Model.aggregate_id == run_id
                    )
                )
                session.add(
                    EventV2Model(
                        aggregate_id=run_id,
                        event_type="unrelated_telemetry",
                        payload="{}",
                        timestamp=observation.timestamp,
                        version=(version or 0) + 1,
                    )
                )
                await session.commit()
            retry = await client.post(case_url + "/record", json={})
            assert retry.status_code == 200, retry.text
            assert retry.json() == legacy
    finally:
        await app.state.engine.dispose()


@pytest.mark.xdist_group("decision_v1_joined_run")
async def test_batch_and_case_reject_incoherent_recorded_verdict(
    tmp_path: Path, frozen_evaluation_probe_result: FrozenEvaluationProbeResult
) -> None:
    await assert_receipt_integrity(Path(frozen_evaluation_probe_result.workspace), tmp_path)


async def assert_predecessor_receipt_integrity(probe: Path, tmp_path: Path) -> None:
    """A malformed predecessor cannot authorize recording the next case."""
    database = tmp_path / "sequence.db"
    shutil.copy2(probe / "probe.db", database)
    batch = json.loads((probe / "prepared-bundle.json").read_text())["batch"]
    clock = datetime.fromisoformat(batch["issued_at"]) + timedelta(seconds=1)
    app = create_app(
        db_path=str(database),
        routine_dirs=[],
        global_config=GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(probe / "repos"),
                    "worktrees_dir": str(probe / "worktrees"),
                }
            }
        ),
    )
    app.dependency_overrides[get_evaluation_clock] = lambda: lambda: clock
    await init_db(app.state.engine)
    try:
        first, second = batch["cases"][:2]
        async with app.state.session_factory() as session:
            first_row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + first["reference"]
            )
            second_row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + second["reference"]
            )
            assert first_row is not None and second_row is not None
            original = first_row.facts
            first_run = original["run_id"]
            second_run = second_row.facts["run_id"]
            await session.delete(second_row)
            await session.commit()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://receipt"
        ) as client:
            for change in ({"case_id": "correction"}, {"accepted_tree_sha": "bad-tree"}):
                async with app.state.session_factory() as session:
                    first_row = await session.get(
                        ReliablePlanQualificationModel, "rpe_verdict_" + first["reference"]
                    )
                    assert first_row is not None
                    first_row.facts = {**original, "verdict": {**original["verdict"], **change}}
                    await session.commit()
                assert (
                    await client.get(f"/api/runs/reliable-plan-evaluation/results/{first_run}")
                ).status_code == 422
                assert (
                    await client.get(
                        f"/api/runs/reliable-plan-evaluation/batches/{batch['reference']}/results"
                    )
                ).status_code == 422
                response = await client.post(
                    f"/api/runs/reliable-plan-evaluation/results/{second_run}/record", json={}
                )
                assert response.status_code == 422, response.text
            async with app.state.session_factory() as session:
                first_row = await session.get(
                    ReliablePlanQualificationModel, "rpe_verdict_" + first["reference"]
                )
                assert first_row is not None
                first_row.facts = original
                await session.commit()
            response = await client.post(
                f"/api/runs/reliable-plan-evaluation/results/{second_run}/record", json={}
            )
            assert response.status_code == 200, response.text
    finally:
        await app.state.engine.dispose()


@pytest.mark.xdist_group("decision_v1_joined_run")
async def test_malformed_predecessor_cannot_authorize_next_record(
    tmp_path: Path, frozen_evaluation_probe_result: FrozenEvaluationProbeResult
) -> None:
    await assert_predecessor_receipt_integrity(
        Path(frozen_evaluation_probe_result.workspace), tmp_path
    )
