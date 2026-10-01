"""Disposable real API for the F03 useTask proof; no model transport or live DB."""

import asyncio
import json
from pathlib import Path
import socket
import tempfile

from httpx import ASGITransport, AsyncClient
import uvicorn

from orchestrator.api import advance_graph_archival_maintenance_once, create_app
from orchestrator.config import GlobalConfig, PathsConfig
from orchestrator.db import init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import seed_run
from tests.integration.git_helpers import _init_repo
from tests.unit.test_task_owner_identity import collision_routine


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="task-owner-product-") as root:
        base = Path(root)
        repo = base / "repos" / "project"
        repo.mkdir(parents=True)
        _init_repo(repo)
        app = create_app(
            db_path=str(base / "proof.db"),
            spawn_agents=False,
            artifact_project_root=base / "artifacts",
            global_config=GlobalConfig(
                paths=PathsConfig(
                    repos_dir=str(base / "repos"), worktrees_dir=str(base / "worktrees")
                )
            ),
        )
        await init_db(app.state.engine)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://proof") as client:
            routine = collision_routine()
            result = await client.post(
                "/api/runs",
                json={
                    "routine_embedded": routine.model_dump(mode="json"),
                    "repo_name": "project",
                    "branch": "main",
                },
            )
            assert result.status_code == 201, result.text
            run_id = result.json()["id"]
            await seed_run(
                app.state.session_factory,
                routine,
                run_id=run_id,
                clock=FakeClock(),
                id_gen=SequentialIdGenerator(),
            )
            while await advance_graph_archival_maintenance_once(app):
                pass
            detail = await client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 200, detail.text
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        receipt = {"run_id": run_id, "url": f"http://127.0.0.1:{port}", "detail": detail.json()}
        Path("/private/tmp/task-identity-api-proof.json").write_text(json.dumps(receipt, indent=2))
        print(json.dumps({"run_id": run_id, "url": receipt["url"]}), flush=True)
        try:
            await uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning")).serve(
                sockets=[sock]
            )
        finally:
            await app.state.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
