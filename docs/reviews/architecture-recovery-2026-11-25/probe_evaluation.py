"""Verify automatic cleanup recovery and the recorded evaluation result.

The entry point creates a temporary five-case scripted evaluation. The comparison
copies that fixture's closed database and runs only snapshot-cleanup effects.
"""

import asyncio
import json
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from orchestrator.api import create_app, get_evaluation_clock
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, GlobalConfig
from orchestrator.db import GraphOutboxModel, ReliablePlanQualificationModel, RunModel, init_db
from orchestrator.graph import (
    SequentialIdGenerator,
    cleanup_applied_ids_view,
    lifecycle_intervention_history_view,
)
from orchestrator.graph_runtime import (
    GraphEventStore,
    OutboxDispatcher,
    build_graph_runtime,
    run_frozen_evaluation_api_probe,
)


class CaseClock:
    def __init__(self, instant: datetime):
        self.instant = instant

    def now(self) -> datetime:
        return self.instant


async def compare_scripted_fixture(source: Path, scratch: Path):
    source = source.resolve()
    scratch.mkdir()
    config = GlobalConfig.model_validate(
        {"paths": {"repos_dir": str(source / "repos"), "worktrees_dir": str(source / "worktrees")}}
    )
    shutil.copy2(source / "probe.db", scratch / "compare.sqlite")
    batch = json.loads((source / "prepared-bundle.json").read_text())["batch"]
    clock = CaseClock(datetime.fromisoformat(batch["issued_at"]) + timedelta(seconds=1))
    app = create_app(
        db_path=str(scratch / "compare.sqlite"),
        artifact_project_root=scratch,
        routine_dirs=[],
        global_config=config,
        auth_disabled=True,
        spawn_agents=False,
    )
    app.dependency_overrides[get_evaluation_clock] = lambda: clock.now
    await init_db(app.state.engine)
    try:
        sessions = app.state.session_factory
        async with sessions() as session:
            runs = (await session.scalars(select(RunModel))).all()
            run = next(
                r
                for r in runs
                if r.config.get("_reliable_plan_evaluation", {}).get("batch_reference")
                == batch["reference"]
                and r.config["_reliable_plan_evaluation"]["case_id"] == "single-batch"
            )
            run_id, checkout = run.id, run.worktree_path
            assert checkout and Path(checkout).is_relative_to(source)
            first_case = next(case for case in batch["cases"] if case["case_id"] == "single-batch")
            prior = await session.get(
                ReliablePlanQualificationModel, "rpe_verdict_" + first_case["reference"]
            )
            assert prior is not None
            original_tree = prior.facts["accepted_tree_sha"]
            assert prior.facts["verdict"]["passed"] and original_tree
            # Re-open this case in the disposable copy and retain the other
            # four receipts so the batch readback can also be verified.
            await session.execute(
                delete(ReliablePlanQualificationModel).where(
                    ReliablePlanQualificationModel.reference
                    == "rpe_verdict_" + first_case["reference"]
                )
            )
            await session.commit()
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
            acknowledged = cleanup_applied_ids_view(projection)
            cleanups = (
                await session.scalars(
                    select(GraphOutboxModel)
                    .where(
                        GraphOutboxModel.run_id == run_id,
                        GraphOutboxModel.kind == "snapshot_cleanup",
                        GraphOutboxModel.status == "completed",
                    )
                    .order_by(GraphOutboxModel.outbox_id)
                )
            ).all()
            cleanup = next(
                item for item in cleanups if acknowledged.get(item.payload.get("cleanup_id"))
            )
            outbox_id = cleanup.outbox_id
            initial_history = lifecycle_intervention_history_view(projection)
            assert initial_history is not None
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://in-process"
        ) as client:
            url = f"/api/runs/reliable-plan-evaluation/results/{run_id}"
            before = await client.get(url)
            assert before.status_code == 409 and "not yet recorded" in before.text, before.text
            # Represent delivery of an already-acknowledged idempotent cleanup
            # whose outbox acknowledgement failed. Recovery and redelivery below
            # are the real production implementations.
            async with sessions() as session:
                row = await session.get(GraphOutboxModel, outbox_id)
                assert row is not None
                row.status, row.attempts, row.last_error = "failed", 3, "probe delivery failure"
                await session.commit()
            _, executor = build_graph_runtime(
                sessions,
                clock,
                SequentialIdGenerator(),
                worktree_path=checkout,
                artifact_store=FilesystemArtifactStore(scratch / "artifacts"),
                runner_type=AgentRunnerType.CODEX_SERVER,
            )
            dispatcher = OutboxDispatcher(sessions, executor, clock)
            requeued = await dispatcher.requeue_failed_snapshot_cleanups_for_startup(
                run_id=run_id, immediate=True
            )
            delivered = await dispatcher.dispatch_pending(
                run_id=run_id, allowed_kinds=frozenset({"snapshot_cleanup"})
            )
            assert [r.outbox_id for r in requeued] == [outbox_id]
            assert [r.outbox_id for r in delivered] == [outbox_id]
            async with sessions() as session:
                store = GraphEventStore(session)
                event = next(
                    e
                    for e in await store.read_run(run_id)
                    if e.event_type == "outbox_requeued" and e.payload["outbox_id"] == outbox_id
                )
                projection, _, _ = await store.load_projection_with_tail(run_id)
                history = lifecycle_intervention_history_view(projection)
                assert history is not None
                graph_position = await store.current_position(run_id)
            assert event.actor.kind.value == "system"
            assert initial_history.manual_outbox_requeues == history.manual_outbox_requeues == 0
            recorded, retry = await asyncio.gather(
                client.post(url + "/record", json={}),
                client.post(url + "/record", json={}),
            )
            recorded.raise_for_status()
            retry.raise_for_status()
            assert recorded.json() == retry.json()
            shown = await client.get(url)
            shown.raise_for_status()
            assert shown.json() == recorded.json()["verdict"]
            assert shown.json()["passed"] and shown.json()["accepted_tree_sha"] == original_tree
            batch_result = await client.get(
                f"/api/runs/reliable-plan-evaluation/batches/{batch['reference']}/results"
            )
            batch_result.raise_for_status()
            member = next(c for c in batch_result.json()["cases"] if c["run_id"] == run_id)
            assert member["recorded_verdict"] == recorded.json() and member["status"] == "passed"
            assert batch_result.json()["status"] == "passed"
            assert graph_position == recorded.json()["graph_position"]
            return {
                "case": "single-batch",
                "before_record_http": before.status_code,
                "outbox_kind": "snapshot_cleanup",
                "delivered_status": delivered[0].status,
                "event": event.event_type,
                "actor": event.actor.kind.value,
                "actor_id": event.actor.id,
                "payload_operator": event.payload["operator"],
                "manual_requeues_before": initial_history.manual_outbox_requeues,
                "manual_requeues_after": history.manual_outbox_requeues,
                "result_http": shown.status_code,
                "recorded_graph_position": graph_position,
                "same_accepted_tree_as_original": True,
                "batch_status_after_record": batch_result.json()["status"],
                "result_equals_recorded_verdict": shown.json() == recorded.json()["verdict"],
                "repeat_returns_identical_receipt": retry.json() == recorded.json(),
                "record_http": recorded.status_code,
                "recorded_passed": recorded.json()["verdict"]["passed"],
                "recorded_violations": recorded.json()["verdict"]["violations"],
            }
    finally:
        await app.state.engine.dispose()


async def main():
    with tempfile.TemporaryDirectory(prefix="task-world-qualification-recovery-") as directory:
        root = Path(directory)
        source = root / "frozen"
        original = await run_frozen_evaluation_api_probe(source)
        assert original.model_calls == 0 and original.batch_status == "passed"
        print(json.dumps(await compare_scripted_fixture(source, root / "comparison"), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
