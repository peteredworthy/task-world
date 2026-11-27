"""All five frozen tasks use public preparation/start and protected readback."""

from pathlib import Path
from datetime import datetime, timedelta
import json

from httpx import ASGITransport, AsyncClient
import pytest

from orchestrator.api import create_app, get_evaluation_clock
from orchestrator.config import GlobalConfig
from orchestrator.db import init_db
from orchestrator.graph_runtime import FrozenEvaluationProbeResult
from tests.integration.evaluation_missing_ownership_proof import (
    assert_unknown_ownership_stops_batch,
)
from tests.qualification_selection import validated_joined_evidence


pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification, pytest.mark.timeout(900)]


@pytest.mark.xdist_group("decision_v1_joined_run")
async def test_five_frozen_cases_reach_exact_api_oracle_outcomes_without_a_model(
    tmp_path: Path,
    frozen_evaluation_probe_result: FrozenEvaluationProbeResult,
) -> None:
    result = frozen_evaluation_probe_result
    isolation = result.cross_batch_isolation
    assert isolation is not None
    assert isolation.successful_run_id != isolation.cancelled_run_id
    assert isolation.simultaneously_owned is True
    assert isolation.successful_run_owned_after_cancel is True
    assert isolation.cancelled_run_owner_drained is True
    assert isolation.cancelled_run_durably_settled is True
    assert isolation.replacement_factory_released is True
    post_stop = result.post_stop_admission
    assert post_stop is not None
    assert post_stop.durably_settled is True
    assert post_stop.run_id not in {isolation.successful_run_id, isolation.cancelled_run_id}
    assert result.joined_run is not None
    validated_joined_evidence(result.joined_run)
    assert "joined_run" not in result.model_dump()
    assert "joined_run" not in json.loads(result.model_dump_json())
    assert "cross_batch_isolation" not in result.model_dump()
    assert "cross_batch_isolation" not in json.loads(result.model_dump_json())
    assert "post_stop_admission" not in result.model_dump()
    assert "post_stop_admission" not in json.loads(result.model_dump_json())
    assert result.evidence_kind == "scripted-infrastructure-only"
    assert result.model_calls == 0
    assert result.refusal_statuses == (422, 422, 409, 409, 422, 422, 422)
    assert result.batch_status == "passed"
    assert result.stopped_batch_reference is not None
    assert result.stop_refusal_statuses == (422, 422)
    assert result.cancelled_batch_reference is not None
    assert result.cancelled_case_status == "cancelled"
    assert (
        len(
            {
                result.batch_reference,
                result.stopped_batch_reference,
                result.cancelled_batch_reference,
            }
        )
        == 3
    )
    assert post_stop.batch_reference not in {
        result.batch_reference,
        result.stopped_batch_reference,
        result.cancelled_batch_reference,
    }
    assert {case["case_id"] for case in result.cases} == {
        "single-batch",
        "dependent-batches",
        "correction",
        "plan-amendment",
        "verifier-negative",
    }
    assert all(case["oracle"]["passed"] and case["owned_processes"] == 0 for case in result.cases)
    assert {case["case_id"]: case["status"] for case in result.cases} == {
        "single-batch": "completed",
        "dependent-batches": "completed",
        "correction": "completed",
        "plan-amendment": "completed",
        "verifier-negative": "paused",
    }
    assert result.cases[0]["run_id"] == isolation.successful_run_id
    prepared = json.loads((Path(result.workspace) / "prepared-bundle.json").read_text())
    qualification_references = {
        case["create_request"]["reliable_plan_qualification_reference"]
        for case in prepared["case_requests"]
    }
    assert len(qualification_references) == len(prepared["case_requests"]) == 5
    after_deadline = datetime.fromisoformat(prepared["batch"]["deadline_at"]) + timedelta(seconds=1)
    config = GlobalConfig.model_validate(
        {
            "paths": {
                "repos_dir": str(Path(result.workspace) / "repos"),
                "worktrees_dir": str(Path(result.workspace) / "worktrees"),
            }
        }
    )
    app = create_app(
        db_path=str(Path(result.workspace) / "probe.db"), routine_dirs=[], global_config=config
    )
    app.dependency_overrides[get_evaluation_clock] = lambda: lambda: after_deadline
    await init_db(app.state.engine)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://late-reader"
        ) as client:
            for case in result.cases:
                response = await client.get(
                    f"/api/runs/reliable-plan-evaluation/results/{case['run_id']}"
                )
                assert response.status_code == 200, response.text
                assert response.json()["passed"], response.text
            cancelled = await client.get(f"/api/runs/{isolation.cancelled_run_id}")
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
            followup = await client.get(f"/api/runs/{post_stop.run_id}")
            assert followup.status_code == 200, followup.text
            assert followup.json()["status"] == "cancelled"
    finally:
        await app.state.engine.dispose()
    await assert_unknown_ownership_stops_batch(
        Path(result.workspace), tmp_path / "unknown-ownership"
    )
