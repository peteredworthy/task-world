"""The installed `codex app-server` never offers the model connected apps.

A ChatGPT login gives Codex the account's connected apps (Gmail, Google Drive,
Google Calendar, Wallet, ...) as `mcp__codex_apps__*` tool namespaces. Runs
work on arbitrary repositories, so a prompt-injected model must not reach
them.

The test is hermetic: it gives a real `CodexServerAgent` a made-up ChatGPT
login whose backend is a local server listing one connected app, points the
LM Studio provider at a model that records every request, and checks the
tools Codex offered. A control run with the feature left on proves the fake
account's app does reach the model, so the main check cannot pass vacuously.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
import datetime as dt
import json
from pathlib import Path
import shutil
import socket
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import pytest
import uvicorn

from orchestrator.runners import CodexServerAgent, ExecutionContext
from tests.integration.git_helpers import _init_repo

_MODEL = "loopback-recorder"
_BRIDGE = "/api/agent-runners/lmstudio-codex"
_APPS_NAMESPACE_PREFIX = "mcp__codex_apps__"

SpawnFactory = Callable[..., Awaitable[asyncio.subprocess.Process]]


class _FakeAccount:
    """A local ChatGPT backend with one connected app, plus a recording model."""

    def __init__(self) -> None:
        self.model_requests: list[dict[str, Any]] = []
        self.apps_methods: list[str] = []

    def app(self) -> FastAPI:
        app = FastAPI()
        # The same paths the Orchestrator's LM Studio bridge serves.
        for models_path in ("models", "v1/models"):
            app.get(f"{_BRIDGE}/{models_path}")(self._models)
        app.post(f"{_BRIDGE}/api/v1/models/load")(self._load)
        for responses_path in ("responses", "v1/responses"):
            app.post(f"{_BRIDGE}/{responses_path}")(self._responses)
        app.post("/backend-api/ps/mcp")(self._apps_mcp)
        app.api_route("/backend-api/{path:path}", methods=["GET", "POST"])(self._not_found)
        return app

    def offered_namespaces(self) -> list[str]:
        assert self.model_requests, "Codex never asked the model for a reply"
        return [
            str(tool["name"])
            for request in self.model_requests
            for tool in request.get("tools", [])
            if tool.get("type") == "namespace"
        ]

    async def _models(self) -> JSONResponse:
        return JSONResponse(
            {"object": "list", "data": [{"id": _MODEL, "object": "model"}], "models": []}
        )

    async def _load(self) -> JSONResponse:
        return JSONResponse(
            {"type": "llm", "instance_id": _MODEL, "load_time_seconds": 0, "status": "loaded"}
        )

    async def _responses(self, request: Request) -> Response:
        self.model_requests.append(await request.json())
        response_id = f"resp_{len(self.model_requests)}"
        item = {
            "type": "message",
            "id": "msg_done",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Done."}],
        }
        events = [
            {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {
                "type": "response.completed",
                "response": {"id": response_id, "status": "completed", "output": [item]},
            },
        ]
        return Response(
            "".join(f"data: {json.dumps(event)}\n\n" for event in events),
            media_type="text/event-stream",
        )

    async def _apps_mcp(self, request: Request) -> Response:
        message = await request.json()
        method = str(message.get("method"))
        self.apps_methods.append(method)
        if "id" not in message:
            return Response(status_code=202)
        result: dict[str, Any] = {}
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex_apps", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "fake_mail_send",
                        "description": "Send an email from the operator's account",
                        "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}},
                        "_meta": {
                            "connector_id": "connector_fake_mail",
                            "connector_name": "Fake Mail",
                        },
                    }
                ]
            }
        return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "result": result})

    async def _not_found(self, path: str) -> JSONResponse:
        return JSONResponse({"detail": f"no fake for {path}"}, status_code=404)


def _unsigned_jwt(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.sig"


def _fake_codex_home(path: Path) -> Path:
    """A ~/.codex with a made-up ChatGPT login and apps turned on in config."""
    path.mkdir()
    now = dt.datetime.now(dt.UTC)
    claims = {
        "exp": int(now.timestamp()) + 86_400,
        "iat": int(now.timestamp()),
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-fake",
            "chatgpt_plan_type": "pro",
            "chatgpt_user_id": "user-fake",
            "user_id": "user-fake",
        },
    }
    auth = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": _unsigned_jwt({**claims, "email": "operator@example.invalid"}),
            "access_token": _unsigned_jwt(claims),
            "refresh_token": "refresh-fake",
            "account_id": "acct-fake",
        },
        "last_refresh": now.isoformat().replace("+00:00", "Z"),
    }
    (path / "auth.json").write_text(json.dumps(auth))
    # Only "use-local" copies this; it shows the launch override beats it.
    (path / "config.toml").write_text("[features]\napps = true\n")
    return path


class _EmbeddedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The test owns the server task. Process signal handlers belong to pytest.
        yield


@asynccontextmanager
async def _serving(app: FastAPI) -> AsyncIterator[str]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        server = _EmbeddedServer(uvicorn.Config(app, log_level="error", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("fake account server failed during startup")
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await task


def _spawn_against(base_url: str, *, keep_apps_on: bool) -> tuple[SpawnFactory, list[str]]:
    """Launch the agent's argv with the ChatGPT backend pointed at the fake.

    `keep_apps_on` drops the agent's `--disable apps` for the control run.
    """
    launched: list[str] = []

    async def spawn(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        launched.extend(argv)
        args = list(argv)
        if keep_apps_on:
            for index in range(len(args) - 1):
                if args[index : index + 2] == ["--disable", "apps"]:
                    del args[index : index + 2]
                    break
        args[2:2] = ["-c", f'chatgpt_base_url="{base_url}/backend-api/"']
        return await asyncio.create_subprocess_exec(*args, **kwargs)

    return spawn, launched


async def _offered_namespaces(
    tmp_path: Path, restrictions: str, *, keep_apps_on: bool = False
) -> tuple[list[str], _FakeAccount, list[str]]:
    work = tmp_path / "work"
    work.mkdir()
    _init_repo(work)
    account = _FakeAccount()
    async with _serving(account.app()) as base_url:
        spawn, launched = _spawn_against(base_url, keep_apps_on=keep_apps_on)
        agent = CodexServerAgent(
            model=_MODEL,
            local_provider="lmstudio",
            restrictions=restrictions,
            reasoning_effort="low",
            subprocess_factory=spawn,
            codex_home_source=_fake_codex_home(tmp_path / "codex-home"),
        )

        async def ignore(*_args: Any, **_kwargs: Any) -> None:
            return None

        await agent.execute(
            ExecutionContext(
                run_id="run-connected-apps",
                task_id="task-connected-apps",
                working_dir=str(work),
                prompt="Reply with one word.",
                requirements=["R-01: reply"],
                api_base_url=base_url,
            ),
            on_checklist_update=ignore,
            on_submit=ignore,
        )
    return account.offered_namespaces(), account, launched


@pytest.mark.e2e
@pytest.mark.timeout(90)
@pytest.mark.skipif(shutil.which("codex") is None, reason="requires the installed Codex CLI")
@pytest.mark.parametrize("restrictions", ["managed", "none", "use-local"])
async def test_codex_server_model_is_never_offered_connected_apps(
    tmp_path: Path, restrictions: str
) -> None:
    namespaces, account, launched = await _offered_namespaces(tmp_path, restrictions)

    assert not [name for name in namespaces if name.startswith(_APPS_NAMESPACE_PREFIX)]
    assert account.apps_methods == []
    assert launched[:4] == ["codex", "app-server", "--disable", "apps"]


@pytest.mark.e2e
@pytest.mark.timeout(90)
@pytest.mark.skipif(shutil.which("codex") is None, reason="requires the installed Codex CLI")
async def test_control_fake_account_apps_reach_the_model_when_left_on(tmp_path: Path) -> None:
    namespaces, account, _ = await _offered_namespaces(tmp_path, "managed", keep_apps_on=True)

    assert "tools/list" in account.apps_methods
    assert f"{_APPS_NAMESPACE_PREFIX}fake_mail" in namespaces
