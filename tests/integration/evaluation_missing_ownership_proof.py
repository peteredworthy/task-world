"""Real POST proof for a terminal case whose later ownership is unconfirmed.

The caller supplies its recorded case. Only a copied DB is changed; frozen
grants, canonical graph history, products, and the source fixture remain
unchanged. The unstarted second member exercises the stop guard's exact reason.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select

from orchestrator.db import (
    ReliablePlanQualificationModel,
    RunModel,
    commit_with_event_outbox,
    create_wired_event_store_v2,
)
from orchestrator.graph import execution_attempts_view
from orchestrator.graph_runtime import (
    GraphEventStore,
    evaluation_hash,
    inspect_execution_resource_settlement,
)
from orchestrator.workflow import GraphRunnerRuntimeObserved
from tests.integration.prepared_runs import RecordedCase


async def assert_unknown_ownership_stops_batch(prepared: RecordedCase, database: Path) -> None:
    now = datetime.fromisoformat(prepared.batch["issued_at"]) + timedelta(seconds=1)
    original = (prepared.workspace / "probe.db").read_bytes()
    async with prepared.reopened(database, now=now) as (app, client):
        async with app.state.session_factory() as session:
            run_id = prepared.case["run_id"]
            run = await session.get(RunModel, run_id)
            assert run is not None
            binding = run.config["_reliable_plan_evaluation"]
            batch_row = await session.get(
                ReliablePlanQualificationModel, binding["batch_reference"]
            )
            assert batch_row is not None
            batch = batch_row.facts
            case_references = [case["reference"] for case in batch["cases"]]
            # Disposable snapshot fixture: return observation to before case recording.
            await session.execute(
                delete(ReliablePlanQualificationModel).where(
                    ReliablePlanQualificationModel.reference.in_(
                        ["rpe_verdict_" + reference for reference in case_references]
                        + ["rpe_stopped_" + batch["reference"]]
                    )
                )
            )
            grants_before = {
                row.reference: (row.facts, row.consumed_by_run_id)
                for row in (
                    await session.scalars(
                        select(ReliablePlanQualificationModel).where(
                            ReliablePlanQualificationModel.reference.in_(case_references)
                        )
                    )
                ).all()
            }
            await GraphEventStore(session).rebuild_read_models(run_id)
            await session.commit()
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
            assert not await inspect_execution_resource_settlement(
                session, run_id=run_id, projection=projection
            )
            attempt = next(iter(execution_attempts_view(projection).values()))
        url = f"/api/runs/reliable-plan-evaluation/results/{run_id}"
        before = await client.get(url)
        assert before.status_code == 409 and "not yet recorded" in before.text, before.text
        async with app.state.session_factory() as session:
            await create_wired_event_store_v2(session).append(
                GraphRunnerRuntimeObserved(
                    run_id=run_id,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    lease_id=attempt.lease_id,
                    lease_generation=attempt.lease_generation,
                    runner_type="codex_server",
                    state="unreported",
                    reason="A later runtime observation has no exact process identity or final settlement.",
                    root_error="Exact process ownership is unavailable in this disposable counterexample.",
                )
            )
            await commit_with_event_outbox(session)
        violation = "unsettled later runtime observation for " + attempt.execution_id
        unknown = await client.get(url)
        assert unknown.status_code == 409 and "not yet recorded" in unknown.text
        caller_pass = await client.post(url + "/record", json={"passed": True})
        assert caller_pass.status_code == 422
        recorded, concurrent = await asyncio.gather(
            client.post(url + "/record", json={}), client.post(url + "/record", json={})
        )
        assert recorded.status_code == 200, recorded.text
        assert concurrent.status_code == 200 and concurrent.json() == recorded.json()
        assert not recorded.json()["verdict"]["passed"]
        assert violation in recorded.json()["verdict"]["violations"]
        readback = await client.get(url)
        assert readback.status_code == 200 and readback.json() == recorded.json()["verdict"]
        retry = await client.post(url + "/record", json={})
        assert retry.status_code == 200 and retry.json() == recorded.json()
        result = await client.get(
            f"/api/runs/reliable-plan-evaluation/batches/{batch['reference']}/results"
        )
        assert result.status_code == 200 and result.json()["status"] == "failed"
        assert violation in result.json()["stop"]["reason"]
        refused = await client.post(f"/api/runs/{prepared.next_run_id}/start", json={})
        assert refused.status_code == 422
        assert refused.json()["detail"] == "evaluation batch stopped: " + violation
        repeated = await client.post(url + "/record", json={})
        assert repeated.status_code == 200 and repeated.json() == recorded.json()
        async with app.state.session_factory() as session:
            await create_wired_event_store_v2(session).append(
                GraphRunnerRuntimeObserved(
                    run_id=run_id,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    lease_id=attempt.lease_id,
                    lease_generation=attempt.lease_generation,
                    runner_type="codex_server",
                    state="unreported",
                    reason="Another observation changed the evidence after recording.",
                    root_error="Ownership remains unavailable.",
                )
            )
            await commit_with_event_outbox(session)
        unchanged_readback = await client.get(url)
        assert unchanged_readback.status_code == 200
        assert unchanged_readback.json() == recorded.json()["verdict"]
        changed_retry = await client.post(url + "/record", json={})
        assert changed_retry.status_code == 422 and "evidence changed" in changed_retry.text
        async with app.state.session_factory() as session:
            grants_after = {
                row.reference: (row.facts, row.consumed_by_run_id)
                for row in (
                    await session.scalars(
                        select(ReliablePlanQualificationModel).where(
                            ReliablePlanQualificationModel.reference.in_(case_references)
                        )
                    )
                ).all()
            }
            assert grants_after == grants_before
            # Simulate a coherent receipt from an older protected oracle in the
            # disposable copy. Current oracle bytes must not govern readback.
            batch_row = await session.get(
                ReliablePlanQualificationModel, binding["batch_reference"]
            )
            grant_row = await session.get(ReliablePlanQualificationModel, binding["reference"])
            verdict_row = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + binding["reference"]
            )
            copied_run = await session.get(RunModel, run_id)
            assert batch_row and grant_row and verdict_row and copied_run
            old_hash = "sha256:" + "0" * 64
            old_batch = {**batch_row.facts, "oracle_sha256": old_hash}
            old_batch_hash = evaluation_hash(old_batch)
            old_grant = {**grant_row.facts, "batch_sha256": old_batch_hash}
            old_binding = {**binding, "authority_sha256": evaluation_hash(old_grant)}
            old_receipt = dict(verdict_row.facts)
            old_receipt.update(batch_sha256=old_batch_hash, oracle_sha256=old_hash)
            old_receipt["verdict"] = {**old_receipt["verdict"], "oracle_sha256": old_hash}
            batch_row.facts = old_batch
            grant_row.facts = old_grant
            verdict_row.facts = old_receipt
            copied_run.config = {**copied_run.config, "_reliable_plan_evaluation": old_binding}
            await session.commit()
        old_read = await client.get(url)
        assert old_read.status_code == 200 and old_read.json() == old_receipt["verdict"]
        old_batch_read = await client.get(
            f"/api/runs/reliable-plan-evaluation/batches/{binding['batch_reference']}/results"
        )
        assert old_batch_read.status_code == 200, old_batch_read.text
        assert old_batch_read.json()["cases"][0]["recorded_verdict"] == old_receipt
        assert (prepared.workspace / "probe.db").read_bytes() == original
