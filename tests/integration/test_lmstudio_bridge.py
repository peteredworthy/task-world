"""The LM Studio bridge and local model discovery, against a scripted LM Studio."""

import json
from collections.abc import AsyncGenerator, Generator

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from tests.loopback_server import LoopbackServer

BRIDGE = "/api/agent-runners/lmstudio-codex"
DISCOVERY = "/api/agent-runners/local-models"


@pytest.fixture
def lmstudio() -> Generator[LoopbackServer, None, None]:
    server = LoopbackServer()
    yield server
    server.close()


@pytest.fixture
async def client(lmstudio: LoopbackServer) -> AsyncGenerator[AsyncClient, None]:
    app = create_app(db_path=":memory:", auth_disabled=True)
    app.state.lmstudio_base_url = lmstudio.url
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as value:
        yield value
    await app.state.engine.dispose()


async def test_bridge_reports_models_loads_and_inference(
    client: AsyncClient, lmstudio: LoopbackServer
) -> None:
    listing = {"object": "list", "data": [{"id": "qwen"}]}
    lmstudio.reply("GET", "/v1/models", listing)
    for path in ("/models", "/v1/models"):
        models = await client.get(BRIDGE + path)
        assert models.status_code == 200
        # Codex reads "models"; LM Studio's own list stays readable next to it.
        assert models.json() == {**listing, "models": []}

    lmstudio.reply(
        "GET",
        "/api/v1/models",
        {
            "models": [
                "noise",
                {"key": "qwen", "loaded_instances": [{"id": "other"}, {"id": "qwen"}]},
                {"key": "renamed", "loaded_instances": [{"id": "renamed:2"}]},
                {"key": "idle", "loaded_instances": []},
            ]
        },
    )
    loaded = await client.post(f"{BRIDGE}/api/v1/models/load", json={"model": "qwen"})
    assert loaded.status_code == 200
    assert (loaded.json()["instance_id"], loaded.json()["status"]) == ("qwen", "loaded")
    for absent in ("renamed", "idle", "unknown"):
        refused = await client.post(f"{BRIDGE}/api/v1/models/load", json={"model": absent})
        assert refused.status_code == 409
        assert absent in refused.json()["detail"]
    # The bridge never asks LM Studio to load anything.
    assert {request.method for request in lmstudio.requests} == {"GET"}

    for bad in ({"content": b"not json"}, {"json": {"model": ""}}, {"json": ["qwen"]}):
        assert (await client.post(f"{BRIDGE}/api/v1/models/load", **bad)).status_code == 422

    prompt = {"model": "qwen", "input": "hello"}
    lmstudio.reply("POST", "/v1/responses", {"output": "hi"})
    for path in ("/responses", "/v1/responses"):
        answer = await client.post(
            BRIDGE + path, json=prompt, headers={"authorization": "Bearer local"}
        )
        assert (answer.status_code, answer.json()) == (200, {"output": "hi"})
        assert answer.headers["content-type"] == "application/json"
        forwarded = lmstudio.requests[-1]
        assert (forwarded.path, forwarded.body) == ("/v1/responses", prompt)
        assert forwarded.authorization == "Bearer local"

    lmstudio.reply("POST", "/v1/responses", {"error": "busy"}, status=429)
    busy = await client.post(f"{BRIDGE}/v1/responses", json=prompt)
    assert (busy.status_code, busy.json()) == (429, {"error": "busy"})


async def test_bridge_answers_502_when_lmstudio_is_wrong_or_gone(
    client: AsyncClient, lmstudio: LoopbackServer
) -> None:
    calls = [
        ("GET", f"{BRIDGE}/v1/models", None),
        ("POST", f"{BRIDGE}/api/v1/models/load", {"model": "qwen"}),
        ("POST", f"{BRIDGE}/v1/responses", {"model": "qwen"}),
    ]
    lmstudio.reply("GET", "/v1/models", ["not", "a", "mapping"])
    assert (await client.get(f"{BRIDGE}/v1/models")).status_code == 502
    lmstudio.reply("GET", "/v1/models", {}, status=500)
    lmstudio.reply("GET", "/api/v1/models", {}, status=500)
    for method, url, body in calls[:2]:
        assert (await client.request(method, url, json=body)).status_code == 502

    lmstudio.reply("GET", "/api/v1/models", ["not", "a", "mapping"])
    assert (await client.post(calls[1][1], json=calls[1][2])).status_code == 409

    lmstudio.close()
    for method, url, body in calls:
        gone = await client.request(method, url, json=body)
        assert gone.status_code == 502
        assert "LM Studio" in gone.json()["detail"]


async def test_local_model_discovery_lists_ids_or_says_why_not(
    client: AsyncClient, lmstudio: LoopbackServer
) -> None:
    async def discover(base_url: str) -> dict[str, object]:
        response = await client.get(DISCOVERY, params={"base_url": base_url})
        assert response.status_code == 200
        return json.loads(response.content)

    lmstudio.reply("GET", "/v1/models", {"data": [{"id": "a"}, {"object": "model"}, {"id": "b"}]})
    assert await discover(f"{lmstudio.url}/v1") == {"models": ["a", "b"]}
    assert await discover(f"{lmstudio.url}/v1/") == {"models": ["a", "b"]}

    lmstudio.reply("GET", "/v1/models", {}, status=503)
    for base_url in (f"{lmstudio.url}/v1", f"{lmstudio.url}/nothing-here"):
        failed = await discover(base_url)
        assert failed["models"] == []
        assert failed["error"]
