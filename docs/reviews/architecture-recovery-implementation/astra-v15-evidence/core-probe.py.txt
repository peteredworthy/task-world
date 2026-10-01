import asyncio
import tempfile
import json
from pathlib import Path
from pydantic import ValidationError
from orchestrator.api import create_app
from orchestrator.config import GlobalConfig, PathsConfig, RoutineSource
from orchestrator.db import init_db, RunRepository, create_engine, create_session_factory
from orchestrator.graph_runtime import GraphExecutionBudget, GraphController, GraphEventStore
from orchestrator.graph import FakeClock, SequentialIdGenerator, build_projection
from httpx import AsyncClient, ASGITransport
from tests.integration.conftest import _init_repo
from tests.unit.test_graph_commands import _event, _active_lease_events, _callback_payload


async def main():
    out = {}
    root = Path(tempfile.mkdtemp(prefix="independent-core-"))
    repos = root / "repos"
    repos.mkdir()
    repo = repos / "proof"
    repo.mkdir()
    _init_repo(repo)
    app = create_app(
        db_path=str(root / "api.db"),
        routine_dirs=[(Path("tests/fixtures/routines"), RoutineSource.LOCAL)],
        global_config=GlobalConfig(
            paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(root / "worktrees"))
        ),
    )
    await init_db(app.state.engine)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://proof") as c:
        out["budget"] = []
        for limit in [0, 1, 16, 17]:
            response = await c.post(
                "/api/runs",
                json={
                    "routine_id": "simple-routine",
                    "repo_name": "proof",
                    "branch": "main",
                    "agent_runner_type": "cli_subprocess",
                    "config": {"graph_execution_budget": {"max_runner_starts": limit}},
                },
            )
            expected = 201 if limit in (1, 16) else 422
            assert response.status_code == expected, response.text
            stored = None
            if expected == 201:
                async with app.state.session_factory() as s:
                    stored = (await RunRepository(s).get(response.json()["id"])).config[
                        "graph_execution_budget"
                    ]["max_runner_starts"]
                assert stored == limit
            try:
                GraphExecutionBudget.model_validate({"max_runner_starts": limit})
                stored_valid = True
            except ValidationError:
                stored_valid = False
            assert stored_valid == (limit in (1, 16))
            out["budget"].append(
                {
                    "value": limit,
                    "HTTP": response.status_code,
                    "persisted": stored,
                    "stored_validation": stored_valid,
                }
            )
    await app.state.engine.dispose()
    out["terminal"] = []
    for terminal in ["completed", "failed", "cancelled"]:
        engine = create_engine(root / f"{terminal}.db")
        await init_db(engine)
        sf = create_session_factory(engine)
        run = "run-1"
        events = _active_lease_events()
        events.append(
            _event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "blocked"}, 3)
        )
        events.append(_event("run_lifecycle_changed", {"to_state": terminal}, 4))
        events = [e.model_copy(update={"run_id": run}) for e in events]
        async with sf() as s:
            await GraphEventStore(s).append_events(run, 0, events)
            await s.commit()
        ctl = GraphController(sf, FakeClock(), SequentialIdGenerator(), auto_dispatch=False)
        rejected = await ctl.handle_command(
            run,
            5,
            "record_decision",
            {
                "decision_type": "approval",
                "node_id": "gate-1",
                "decision": "approved",
                "decider": {"kind": "human", "id": "operator"},
            },
        )
        assert [e.event_type for e in rejected.events] == ["command_rejected"]
        assert "terminal run" in rejected.events[0].payload["reason"]
        callback = _callback_payload(
            payload={"payload_hash": "hash-late", "output_records": []},
            payload_hash="hash-late",
            complete_node=False,
            is_mutating=False,
        )
        accepted = await ctl.handle_command(
            run, rejected.projection_position, "submit_callback", callback
        )
        assert [e.event_type for e in accepted.events] == (
            ["callback_accepted"] if terminal == "completed" else ["callback_rejected_stale"]
        )
        out["terminal"].append(
            {
                "state": terminal,
                "decision": [e.event_type for e in rejected.events],
                "callback": [(e.event_type, e.payload) for e in accepted.events],
            }
        )
        async with sf() as s:
            durable = await GraphEventStore(s).read_run(run)
        replay = build_projection(durable)
        read = await ctl.read_projection(run)
        assert replay == read
        await engine.dispose()
        engine = create_engine(root / f"{terminal}.db")
        sf = create_session_factory(engine)
        restarted = GraphController(sf, FakeClock(), SequentialIdGenerator(), auto_dispatch=False)
        assert await restarted.read_projection(run) == replay
        await engine.dispose()
    print(json.dumps(out, indent=2, default=str))


asyncio.run(main())
