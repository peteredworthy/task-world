import asyncio
import tempfile
import json
from pathlib import Path
import httpx
from orchestrator.api import create_app
from orchestrator.config import RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import GraphEventStore
from tests.integration.test_graph_run_driver import _create_graph_run, _init_repo
from tests.integration.test_graph_runner_e2e import _seed_active_run, FixedClock, SequentialIds


async def main():
    root = Path(tempfile.mkdtemp(prefix="gap-r02-", dir="/private/tmp"))
    engine = create_engine(str(root / "test.db"))
    factory = create_session_factory(engine)
    routine = RoutineConfig(
        id="large",
        name="Large",
        steps=[
            StepConfig(
                id="S-01",
                title="step",
                tasks=[TaskConfig(id=f"T-{i:03}", title=f"Task {i}") for i in range(80)],
            )
        ],
    )
    await init_db(engine)
    repo = root / "repo"
    _init_repo(repo)
    await _create_graph_run(factory, routine, run_id="gap-r02", repo=repo)
    await _seed_active_run(factory, "gap-r02", FixedClock(), SequentialIds(), routine=routine)
    async with factory() as s:
        await GraphEventStore(s).rebuild_read_models("gap-r02")
        await GraphEventStore(s).rebuild_archival_views("gap-r02")
        await s.commit()
    app = create_app(
        db_path=str(root / "test.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=root,
        routine_dirs=[],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://probe"
    ) as c:
        first = await c.get("/api/runs/gap-r02/graph/topology")
        f = first.json()
        second = await c.get(
            "/api/runs/gap-r02/graph/topology",
            params={"cursor": f["next_cursor"], "expected_position": f["event_count"]},
        )
        g = second.json()
        target = "S-01/T-079"
        print(
            json.dumps(
                {
                    "first_status": first.status_code,
                    "first_nodes": len(f["nodes"]),
                    "truncated": f["truncated"],
                    "next_cursor": f["next_cursor"],
                    "target_first": [n for n in f["nodes"] if n.get("task_region_id") == target],
                    "second_nodes": len(g["nodes"]),
                    "target_second": [
                        n["node_id"] for n in g["nodes"] if n.get("task_region_id") == target
                    ],
                    "first_keys": list(f),
                }
            )
        )
    await engine.dispose()


asyncio.run(main())
