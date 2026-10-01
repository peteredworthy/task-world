import asyncio
import contextlib
import hashlib
import json
import socket
import tempfile
from pathlib import Path
import httpx
import uvicorn
from orchestrator.api import create_app
from orchestrator.config import GlobalConfig


class OwnedServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def main():
    root = Path(tempfile.mkdtemp(prefix="architecture-normal-startup-"))
    paths = [
        Path("src/orchestrator/api/app.py"),
        Path("src/orchestrator/graph_runtime/__init__.py"),
        Path("src/orchestrator/graph/__init__.py"),
    ]
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    app = create_app(
        db_path=str(root / "normal.db"),
        routine_dirs=[],
        auth_disabled=True,
        spawn_agents=False,
        artifact_project_root=root,
        global_config=GlobalConfig(),
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = OwnedServer(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(30):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            health = await client.get("/health")
            runners = await client.get("/api/agent-runners")
            runs = await client.get("/api/runs")
            assert health.status_code == runners.status_code == runs.status_code == 200
            result = {
                "health": health.json(),
                "runner_status": runners.status_code,
                "runners": runners.json(),
                "runs": runs.json(),
                "port": port,
                "root": str(root),
            }
    finally:
        server.should_exit = True
        async with asyncio.timeout(30):
            await task
        sock.close()
    after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    result.update(
        {
            "server_exit": task.result(),
            "source_before": before,
            "source_after": after,
            "source_equal": before == after,
            "criteria": "criteria-v7",
            "proof": "actual TCP server with normal lifespan startup and shutdown; disposable empty SQLite/artifacts; no runs or model transport",
        }
    )
    Path(
        "docs/reviews/architecture-recovery-implementation/normal-startup-evidence.json"
    ).write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {
                "health_status": health.status_code,
                "runner_status": runners.status_code,
                "runs_status": runs.status_code,
                "source_equal": before == after,
                "root": str(root),
            }
        )
    )


asyncio.run(main())
