"""A disposable, authenticated Orchestrator served on a free local port.

Tests that drive an installed runner (the Codex CLI, `codex app-server`) need a
real HTTP server: the runner process calls back into it for graph tools and,
with a scripted model, for inference too.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
import secrets
import socket

from fastapi import FastAPI
from httpx import AsyncClient
import jwt
import uvicorn

from orchestrator.api import create_app
from orchestrator.config import GlobalConfig
from orchestrator.envfiles import EnvFileLifecycle, EnvFileStore


class _EmbeddedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The test owns the server task. Process signal handlers belong to pytest.
        yield


@asynccontextmanager
async def running_graph_app(
    workspace: Path,
    install: Callable[[FastAPI, str], None],
    *,
    auth_disabled: bool = False,
) -> AsyncIterator[AsyncClient]:
    """Serve an Orchestrator for `workspace` and yield an operator client.

    `install(app, base_url)` runs before the server starts, so a test can add
    routes (a scripted model) and set app state that needs the server's URL.
    `auth_disabled` matches `scripts/serve.py`, which serves without auth.
    """
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        secret = secrets.token_urlsafe(32)
        app = create_app(
            db_path=str(workspace / "orchestrator.db"),
            auth_disabled=auth_disabled,
            jwt_secret=secret,
            global_config=GlobalConfig.model_validate(
                {
                    "server": {"port": port},
                    "paths": {
                        "repos_dir": str(workspace / "repos"),
                        "worktrees_dir": str(workspace / "worktrees"),
                    },
                }
            ),
            artifact_project_root=workspace,
        )
        # Lifespan cleans orphaned env snapshots, so give it this test's store.
        app.state.envfile_store = EnvFileStore(workspace / "env-store")
        app.state.env_lifecycle = EnvFileLifecycle(app.state.envfile_store)
        install(app, base_url)
        server = _EmbeddedServer(
            uvicorn.Config(app, log_level="error", lifespan="on", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("disposable Orchestrator failed during startup")
                    await asyncio.sleep(0.02)
            operator_token = jwt.encode({"sub": "test-operator"}, secret, algorithm="HS256")
            async with AsyncClient(
                base_url=base_url,
                headers={"Authorization": f"Bearer {operator_token}"},
                trust_env=False,
            ) as client:
                yield client
        finally:
            server.should_exit = True
            await task
