"""Frozen evaluation cases through the public API, without a model.

All tests share one running bench. One case runs to a passing verdict beside a
batch that is cancelled; its receipt then resists tampering in copied databases.
The histories that the other four cases must show are proven in
``test_frozen_evaluation_outcomes.py``; here a batch meets their verdicts as
recorded facts.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import (
    EventV2Model,
    ReliablePlanQualificationModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    StoredArtifactRef,
    execution_attempts_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime import (
    EvaluationAdmissionError,
    EvaluationOracleVerdict,
    FrozenEvaluationBench,
    GraphEventStore,
    record_evaluation_case_verdict,
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from tests.integration.evaluation_missing_ownership_proof import (
    assert_unknown_ownership_stops_batch,
)
from tests.integration.prepared_runs import RecordedCase, evaluation_bench, reopened

pytestmark = [
    pytest.mark.graph_qualification,
    pytest.mark.timeout(120),
    pytest.mark.xdist_group("frozen_evaluation_bench"),
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest.fixture(scope="module")
async def bench(tmp_path_factory: pytest.TempPathFactory) -> AsyncGenerator[FrozenEvaluationBench]:
    async with evaluation_bench(tmp_path_factory.mktemp("frozen") / "probe") as bench:
        yield bench


@pytest.fixture(scope="module")
async def recorded_case(bench: FrozenEvaluationBench) -> RecordedCase:
    """The first frozen case after its real run, beside an unstarted second case."""
    batch, doomed_batch = await bench.preflight(), await bench.preflight()
    first, second = batch["case_requests"][:2]
    later = await bench.create(second)
    await bench.refused_start(later, "the second case started before the first")
    run_id, doomed = [await bench.create(b["case_requests"][0]) for b in (batch, doomed_batch)]
    for held in (run_id, doomed):
        bench.hold_worker(held, first_execution=True)
    await bench.start(doomed)
    async with asyncio.TaskGroup() as group:
        running = group.create_task(bench.exercise_case(first, run_id, expected_pass=True))
        cancelled = await bench.cancel_beside(doomed, run_id)
        doomed_results = await bench.record_cancelled_batch(doomed, doomed_batch)
        bench.release_worker(run_id)
    return RecordedCase(
        workspace=bench.root,
        batch=batch["batch"],
        case=running.result(),
        next_run_id=later,
        cancelled_beside=cancelled,
        cancelled_batch=doomed_results,
    )


def _during(recorded: RecordedCase) -> datetime:
    return datetime.fromisoformat(recorded.batch["issued_at"]) + timedelta(seconds=1)


async def test_changed_request_or_agent_cannot_start_a_frozen_case(
    bench: FrozenEvaluationBench,
) -> None:
    bundle = await bench.preflight()
    references = {
        entry["create_request"]["reliable_plan_qualification_reference"]
        for entry in bundle["case_requests"]
    }
    assert len(references) == len(bundle["case_requests"]) == 5
    _, refusals = await bench.refuse_changed_instructions(bundle["case_requests"][0])
    # altered config, replayed request, unsettled record, prompt, profile, missing Agent
    assert refusals == (422, 409, 409, 422, 422, 422)


async def test_each_accepted_product_is_bound_into_the_next_decision(
    recorded_case: RecordedCase, bench: FrozenEvaluationBench
) -> None:
    async with bench.sessions() as session:
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
            recorded_case.case["run_id"]
        )
    records = output_record_payloads_view(projection)
    executions = {
        attempt.node_id: attempt.execution_id
        for attempt in execution_attempts_view(projection).values()
    }
    assert len(executions) == len(set(executions.values()))
    assert len(executions) == len(execution_attempts_view(projection))
    assert {a.state for a in execution_attempts_view(projection).values()} == {"finalized"}
    assert not any(lease.state == "active" for lease in leases_view(projection).values())

    answers = {
        record.value.family: record
        for record in records.values()
        if record.record_type == "decision_answer"
    }
    assert set(answers) == {
        "discovery_brief",
        "verification_decision",
        "batch_decision",
        "work_result",
    }
    (snapshot,) = [r for r in records.values() if r.record_type == "routine_snapshot"]
    (requirement,) = [r for r in records.values() if r.record_type == "requirement_record"]
    assert answers["discovery_brief"].value.bound_input_record_ids == [
        snapshot.record_id,
        requirement.record_id,
    ]
    (plan,) = [
        record
        for record in records.values()
        if record.record_type == "semantic_artifact"
        and record.value.schema_id == "orchestrator.reliable-plan.decision-plan"
    ]
    assert plan.value.requirement_ids == ["dynamic_feature_acceptance"]
    assert plan.value.provenance == {
        "source": "agent_submit",
        "execution_id": executions[plan.producer_node_id],
    }
    (plan_report,) = [
        record
        for record in records.values()
        if record.record_type == "verification_report"
        and plan.record_id in record.evaluated_record_ids
        and record.producer_node_id in executions
        and (node_payload_view(projection, record.producer_node_id) or {})["semantic_stage"]
        == "plan_verification"
    ]
    assert plan_report.outcome == "passed"
    assert plan_report.evaluated_record_ids == [requirement.record_id, plan.record_id]
    assert plan.record_id in answers["batch_decision"].value.bound_input_record_ids


async def test_an_accepted_plan_can_be_checked_again_from_its_receipt_alone(
    recorded_case: RecordedCase, bench: FrozenEvaluationBench, tmp_path: Path
) -> None:
    """A planner whose plan was refused starts its next attempt from this replay."""
    run_id = recorded_case.case["run_id"]
    async with bench.sessions() as session:
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        events = await GraphEventStore(session).read_run(run_id)
    (planner,) = [
        record.producer_node_id
        for record in output_record_payloads_view(projection).values()
        if record.record_type == "semantic_artifact"
        and record.value.schema_id == "orchestrator.reliable-plan.decision-plan"
    ]
    (receipt,) = [
        event.payload["decision_answer_receipt_ref"]
        for event in events
        if event.event_type == "runner_submission_staged" and event.payload["node_id"] == planner
    ]
    isolated = create_engine(tmp_path / "isolated.db")
    await init_db(isolated)
    try:
        replay = await replay_decision_answer_receipt(
            artifact_store=FilesystemArtifactStore(recorded_case.workspace / "artifacts"),
            evidence_ref=StoredArtifactRef.model_validate(receipt),
            authorization_session_factory=bench.sessions,
            isolated_session_factory=create_session_factory(isolated),
            run_id=run_id,
            worktree_path=resolve_orchestrator_source_root(),
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
    finally:
        await isolated.dispose()
    assert (replay.original_status, replay.replayed) == ("accepted", True)


async def test_cancelling_one_batch_leaves_the_other_batch_running(
    recorded_case: RecordedCase,
) -> None:
    """The surviving case went on to pass after its neighbour was cancelled."""
    assert recorded_case.cancelled_beside["status"] == "cancelled"
    assert recorded_case.cancelled_batch["stop"]["run_id"] == recorded_case.cancelled_beside["id"]
    assert (recorded_case.case["status"], recorded_case.case["oracle"]["passed"]) == (
        "completed",
        True,
    )


async def test_frozen_case_reaches_its_protected_verdict_through_the_public_api(
    recorded_case: RecordedCase, tmp_path: Path
) -> None:
    case = recorded_case.case
    assert (case["case_id"], case["status"]) == ("single-batch", "completed")
    assert case["oracle"]["passed"] and case["oracle"]["violations"] == []
    async with recorded_case.reopened(tmp_path / "next.db", now=_during(recorded_case)) as (
        _,
        client,
    ):
        # The verdict admits the next case, also in a new server process.
        started = await client.post(f"/api/runs/{recorded_case.next_run_id}/start", json={})
        assert started.status_code == 202, started.text
    after_deadline = datetime.fromisoformat(recorded_case.batch["deadline_at"]) + timedelta(
        seconds=1
    )
    async with recorded_case.reopened(tmp_path / "late.db", now=after_deadline) as (_, client):
        late = await client.get(f"/api/runs/reliable-plan-evaluation/results/{case['run_id']}")
        assert late.status_code == 200, late.text
        assert late.json() == case["oracle"]


async def test_batch_and_case_reject_incoherent_recorded_verdict(
    recorded_case: RecordedCase, tmp_path: Path
) -> None:
    """Both public readers reject incoherent persisted verdicts in a copied database."""
    batch = recorded_case.batch
    async with recorded_case.reopened(tmp_path / "copy.db", now=_during(recorded_case)) as (
        app,
        client,
    ):
        case = batch["cases"][0]
        async with app.state.session_factory() as session:
            row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
            )
            assert row is not None
            original = row.facts
            run_id = original["run_id"]
        case_url = f"/api/runs/reliable-plan-evaluation/results/{run_id}"
        batch_url = f"/api/runs/reliable-plan-evaluation/batches/{batch['reference']}/results"
        assert (await client.get(case_url)).status_code == 200
        assert (await client.get(batch_url)).status_code == 200
        for change in (
            {"case_id": "correction"},
            {"accepted_tree_sha": "bad-tree"},
            {"oracle_sha256": "sha256:" + "0" * 64},
        ):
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
                select(func.max(EventV2Model.version)).where(EventV2Model.aggregate_id == run_id)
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

        # A historical receipt cannot show that this observation predates it.
        async with app.state.session_factory() as session:
            row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + case["reference"]
            )
            assert row is not None
            row.facts = legacy
            await session.commit()
        unknown = await client.get(batch_url)
        assert unknown.json()["cases"][0]["status"] == "failed"

        # It is safely retryable when the graph head proves every remaining
        # observation predates recording.
        async with app.state.session_factory() as session:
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
                select(func.max(EventV2Model.version)).where(EventV2Model.aggregate_id == run_id)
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


async def test_malformed_predecessor_cannot_authorize_next_record(
    recorded_case: RecordedCase, tmp_path: Path
) -> None:
    batch, now = recorded_case.batch, _during(recorded_case)
    first, second = batch["cases"][:2]
    passing = EvaluationOracleVerdict(
        case_id=second["case_id"],
        passed=True,
        oracle_sha256=batch["oracle_sha256"],
        accepted_tree_sha=None,
        violations=(),
        causal_record_ids=(),
    )
    async with recorded_case.reopened(tmp_path / "sequence.db", now=now) as (app, _):

        async def record_second_after(**changes: str) -> None:
            async with app.state.session_factory() as session:
                row = await session.get(
                    ReliablePlanQualificationModel, "rpe_verdict_" + first["reference"]
                )
                assert row is not None
                row.facts = {**row.facts, "verdict": {**row.facts["verdict"], **changes}}
                await session.flush()
                await record_evaluation_case_verdict(
                    session, run_id=recorded_case.next_run_id, now=now, verdict=passing
                )

        for change in ({"case_id": "correction"}, {"accepted_tree_sha": "bad-tree"}):
            with pytest.raises(EvaluationAdmissionError, match="prior-case evidence"):
                await record_second_after(**change)
        await record_second_after()


async def test_unknown_later_ownership_stops_the_batch(
    recorded_case: RecordedCase, tmp_path: Path
) -> None:
    await assert_unknown_ownership_stops_batch(recorded_case, tmp_path / "unknown.db")


async def test_batch_needs_every_case_in_order_and_a_failure_stops_only_itself(
    bench: FrozenEvaluationBench, tmp_path: Path
) -> None:
    async def record(run_id: str, case_id: str, oracle: str, *, passed: bool) -> None:
        verdict = EvaluationOracleVerdict.model_validate(
            {
                "case_id": case_id,
                "passed": passed,
                "oracle_sha256": oracle,
                "accepted_tree_sha": None,
                "violations": () if passed else ("wrong protocol",),
                "causal_record_ids": (),
            }
        )
        async with bench.sessions() as session:
            await record_evaluation_case_verdict(
                session, run_id=run_id, now=datetime.now(UTC), verdict=verdict
            )
            await session.commit()

    complete, stopped = await bench.preflight(), await bench.preflight()
    oracle = complete["batch"]["oracle_sha256"]
    entries = complete["case_requests"]
    runs = [await bench.create(entry) for entry in entries]
    for index, (entry, run_id) in enumerate(zip(entries, runs, strict=True)):
        if index:
            assert (await bench.batch_results(complete))["status"] == "incomplete"
        if index + 1 < len(runs):
            next_run, next_case = runs[index + 1], entries[index + 1]["case_id"]
            with pytest.raises(EvaluationAdmissionError, match="requires a recorded passing"):
                await record(next_run, next_case, oracle, passed=True)
            await bench.refused_start(next_run, "a case started before its predecessor")
        await record(run_id, entry["case_id"], oracle, passed=True)
    result = await bench.batch_results(complete)
    assert (result["status"], result["complete"], result["stop"]) == ("passed", True, None)

    first, second = stopped["case_requests"][:2]
    first_run, second_run = await bench.create(first), await bench.create(second)
    await record(first_run, first["case_id"], oracle, passed=False)
    result = await bench.batch_results(stopped)
    assert (result["status"], result["stop"]["reason"]) == ("failed", "wrong protocol")
    assert await bench.refused_start(second_run, "a failed case did not stop its batch") == 422
    assert (await bench.batch_results(complete))["status"] == "passed"
    fresh = await bench.preflight()
    fresh_run = await bench.create(fresh["case_requests"][0])
    # Admission alone is enough here: the new server process has no runner.
    async with reopened(bench.root, tmp_path / "restarted.db", now=datetime.now(UTC)) as (
        _,
        client,
    ):
        for run_id, status in ((second_run, 422), (fresh_run, 202)):
            started = await client.post(f"/api/runs/{run_id}/start", json={})
            assert started.status_code == status, started.text
