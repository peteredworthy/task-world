import asyncio
import json
import hashlib
import time
from pathlib import Path
from sqlalchemy import select, func
from httpx import AsyncClient, ASGITransport
from orchestrator.db import (
    create_engine,
    create_session_factory,
    EventV2Model,
    RunModel,
    ProjectionRegistry,
    RunStateProjector,
    bootstrap_from_jsonl,
)
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.api import create_app

root = Path("/private/tmp/architecture-recovery-r03-full-1790798722")


async def signature(s):
    counts = (
        await s.execute(
            select(func.count(), func.max(EventV2Model.position)).select_from(EventV2Model)
        )
    ).one()
    runs = (
        await s.execute(
            select(
                RunModel.id, RunModel.execution_mode, RunModel.status, RunModel.runner_type
            ).order_by(RunModel.id)
        )
    ).all()
    return {"events": list(counts), "runs": [list(r) for r in runs]}


async def main():
    engine = create_engine(root / "restored.db")
    factory = create_session_factory(engine)
    registry = ProjectionRegistry()
    registry.register(RunStateProjector())
    async with factory() as s:
        before = await signature(s)
        await bootstrap_from_jsonl(s, root / "journal/history.jsonl", registry)
        await s.commit()
        after = await signature(s)
        assert before == after
        ids = list(
            (
                await s.execute(
                    select(RunModel.id)
                    .where(RunModel.execution_mode == "graph")
                    .order_by(RunModel.id)
                )
            ).scalars()
        )
    print(
        json.dumps(
            {
                "phase": "idempotence",
                "events": before["events"],
                "graph_runs": len(ids),
                "unchanged": True,
            }
        ),
        flush=True,
    )
    owners = []
    for run_id in ids:
        started = time.monotonic()
        try:
            async with factory() as s:
                store = GraphEventStore(s)
                await store.ensure_runtime_projection_checkpoint(run_id)
                await store.ensure_read_models(run_id)
                await s.commit()
                snapshot = await store.read_current_projection_snapshot(run_id)
                graph_position = await store.current_position(run_id)
                owners.append(
                    {
                        "run_id": run_id,
                        "ready": snapshot is not None or graph_position == 0,
                        "unstarted_no_graph_history": graph_position == 0,
                        "graph_position": snapshot.position if snapshot else None,
                        "seconds": time.monotonic() - started,
                    }
                )
        except Exception as exc:
            owners.append(
                {
                    "run_id": run_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "seconds": time.monotonic() - started,
                }
            )
        print(json.dumps({"phase": "read_owner", "result": owners[-1]}), flush=True)
    await engine.dispose()
    app = create_app(
        db_path=str(root / "restored.db"),
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=root / "readback-artifacts",
        routine_dirs=[],
    )
    responses = []
    async with AsyncClient(
        transport=ASGITransport(app, raise_app_exceptions=False), base_url="http://read-only-proof"
    ) as client:
        for run_id in ids:
            r = await client.get("/api/runs/" + run_id)
            body = r.json()
            responses.append(
                {
                    "run_id": run_id,
                    "http_status": r.status_code,
                    "status": body.get("status"),
                    "graph_summary_available": body.get("graph_step_summary_available"),
                    "error": body.get("detail") if r.status_code != 200 else None,
                }
            )
    async with app.state.session_factory() as s:
        final = await signature(s)
        assert final == after
    await app.state.engine.dispose()
    result = {
        "idempotence_unchanged": True,
        "canonical_and_run_rows_unchanged_after_read_owners": True,
        "graph_runs": len(ids),
        "owners": owners,
        "api": responses,
        "source_digests": {
            p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
            for p in [
                "src/orchestrator/db/bootstrap.py",
                "src/orchestrator/db/projections/registry.py",
                "src/orchestrator/graph_runtime/store.py",
                "src/orchestrator/graph_runtime/lifecycle_view.py",
                "src/orchestrator/graph_runtime/lifecycle_service.py",
                "src/orchestrator/api/routers/runs.py",
            ]
        },
    }
    Path("/private/tmp/r03-safe-populated-readback.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)
    assert all(o.get("ready") for o in owners), owners
    assert all(r["http_status"] == 200 for r in responses), responses


asyncio.run(main())
