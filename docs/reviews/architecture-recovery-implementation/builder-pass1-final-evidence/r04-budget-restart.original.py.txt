import asyncio
import tempfile
import json
from pathlib import Path
from orchestrator.api import create_app
from httpx import AsyncClient, ASGITransport
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import GraphEventStore
from tests.integration.test_graph_run_driver import (
    test_configured_runner_start_budget_blocks_seventeenth_start,
    _shared_driver,
    SubmitAgent,
    GradingAgent,
    FixedClock,
    SequentialIds,
)


async def main():
    root = Path(tempfile.mkdtemp(prefix="budget-restart-proof-"))
    db = root / "proof.db"
    engine = create_engine(db)
    await init_db(engine)
    sf = create_session_factory(engine)
    await test_configured_runner_start_budget_blocks_seventeenth_start((engine, sf), root)
    async with sf() as s:
        before = await GraphEventStore(s).run_effort_accounting("graph-runner-start-budget")
    await engine.dispose()
    engine = create_engine(db)
    sf = create_session_factory(engine)
    dispatched = []
    driver = _shared_driver(
        sf,
        repo=root / "repo-runner-start-budget",
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=FixedClock(),
        ids=SequentialIds(),
    )
    result = await driver.run("graph-runner-start-budget")
    async with sf() as s:
        after = await GraphEventStore(s).run_effort_accounting("graph-runner-start-budget")
        events = await GraphEventStore(s).read_run("graph-runner-start-budget")
    assert before.runner_execution_count == after.runner_execution_count == 16
    assert after.remaining_run_allowance == 0 and dispatched == []
    assert result.completed is False
    assert result.blocked_reason == "graph_execution_budget_exhausted: runner starts 16/16", (
        result.blocked_reason
    )
    app = create_app(db_path=str(db))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://proof") as c:
        r = await c.get("/api/runs/graph-runner-start-budget")
        assert r.status_code == 200, r.text
        public = {k: r.json().get(k) for k in ["status", "pause_reason", "last_error", "config"]}
        assert public["last_error"] == "graph_execution_budget_exhausted: runner starts 16/16", (
            public
        )
        r = await c.get("/api/runs/graph-runner-start-budget/evidence-digest")
        assert r.status_code == 200, r.text
        digest = {
            k: r.json().get(k)
            for k in ["status", "graph_state", "effort_accounting", "blockers", "run_summary"]
        }
        assert (
            digest["effort_accounting"]["runner_execution_count"] == 16
            and digest["effort_accounting"]["remaining_run_allowance"] == 0
        )
    await app.state.engine.dispose()
    print(
        json.dumps(
            {
                "public_readback": public,
                "public_evidence_digest": digest,
                "database": str(db),
                "before": before.model_dump(mode="json"),
                "after_restart": after.model_dump(mode="json"),
                "new_dispatches": dispatched,
                "blocked_reason": result.blocked_reason,
                "baseline_events": sum(e.event_type == "runner_baseline_recorded" for e in events),
            },
            indent=2,
        )
    )
    await engine.dispose()


asyncio.run(main())
