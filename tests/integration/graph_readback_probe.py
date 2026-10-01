"""Disposable production graph execution and actual API readback for UI proof.

No model transport, live database or existing checkout is used. --output retains
proof; --serve exposes the same ASGI app for manual browser verification.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.config import GlobalConfig
from orchestrator.db import init_db
from orchestrator.graph_runtime import GraphDispatchContext, GraphEventStore
from orchestrator.runners import OutputBatcher
from tests.integration.test_graph_default_carrier import (
    _create_graph_run,
    _driver,
    _init_repo,
    _single_step_routine,
)


async def probe(*, output: Path | None = None, serve: int | None = None) -> dict[str, Any]:
    with TemporaryDirectory(prefix="graph-readback-") as raw:
        root = Path(raw)
        repo = root / "repo"
        _init_repo(repo)
        app = create_app(
            db_path=str(root / "proof.db"),
            auth_disabled=True,
            global_config=GlobalConfig(),
            artifact_project_root=root,
            spawn_agents=False,
        )
        try:
            await init_db(app.state.engine)
            sessions = app.state.session_factory
            run_id = "graph-readback-proof"
            await _create_graph_run(sessions, _single_step_routine(), run_id=run_id, repo=repo)
            order: list[str] = []
            batcher = OutputBatcher(session_factory=sessions)

            async def output_lines(context: GraphDispatchContext, lines: list[str]) -> None:
                task_id = str(context.node_payload.get("task_id") or context.node_id)
                for line in lines:
                    await batcher.add_line(context.run_id, task_id, 1, line)

            outcome = await _driver(
                sessions,
                repo=repo,
                dispatch_order=order,
                on_agent_output=output_lines,
                record_usage=True,
            ).run(run_id)
            assert outcome.completed
            await batcher.flush()
            async with sessions() as session:
                await GraphEventStore(session).ensure_node_detail_summaries(run_id)
                await session.commit()
            results: dict[str, Any] = {}
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://probe"
            ) as client:
                for endpoint in ("", "/trace", "/trace?limit=1", "/evidence-digest", "/activity"):
                    response = await client.get(f"/api/runs/{run_id}{endpoint}")
                    assert response.status_code == 200, response.text
                    results[endpoint or "/detail"] = response.json()
                cursor = results["/trace?limit=1"]["next_before"]
                response = await client.get(f"/api/runs/{run_id}/trace?limit=1&before={cursor}")
                assert response.status_code == 200
                results["/trace-second-page"] = response.json()
                node_id = results["/trace"]["executions"][0]["node_id"]
                node_response = await client.get(
                    f"/api/runs/{run_id}/graph/nodes/{node_id}?payload_mode=full"
                )
                assert node_response.status_code == 200
                results["/node"] = node_response.json()
            record = {
                "model_transport_used": False,
                "completed": outcome.completed,
                "dispatch_order": order,
                "responses": results,
            }
            if output is not None:
                output.write_text(json.dumps(record, indent=2) + "\n")
            if serve is not None:
                import uvicorn

                print(f"READBACK_SERVER=http://127.0.0.1:{serve}", flush=True)
                server = uvicorn.Server(
                    uvicorn.Config(
                        app, host="127.0.0.1", port=serve, lifespan="off", log_level="warning"
                    )
                )
                await server.serve()
            return record
        finally:
            await app.state.engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--serve", type=int)
    args = parser.parse_args()
    result = asyncio.run(probe(output=args.output, serve=args.serve))
    print("GRAPH_READBACK_RESULT=" + json.dumps(result))


if __name__ == "__main__":
    main()
