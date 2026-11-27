"""Per-execution MCP transport, tool isolation, and authentication on the graph mount."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from orchestrator.api import GraphMcpDispatcher, create_app
from orchestrator.api.auth import create_token
from orchestrator.graph_runtime.graph_mcp_registry import GraphMcpExecutionRegistry
from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server


async def _noop_submit_graph_patch(payload: dict[str, Any]) -> str:
    return "accepted"


async def test_real_graph_mcp_server_is_reachable_through_the_real_dispatcher() -> None:
    registry = GraphMcpExecutionRegistry()
    mcp = build_graph_mcp_server(_noop_submit_graph_patch, None)
    token = "smoke-test-token"
    registry.register(token, mcp.sse_app(mount_path="/"))
    dispatcher = GraphMcpDispatcher(registry)

    transport = ASGITransport(app=dispatcher)
    async with AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        with anyio.move_on_after(0.2):
            async with client.stream("GET", f"/mcp-graph/{token}/sse") as response:
                assert response.status_code == 200
                assert "text/event-stream" in response.headers.get("content-type", "")

        messages_response = await client.post(f"/mcp-graph/{token}/messages/", content=b"{}")
        assert messages_response.status_code != 404


async def test_unknown_token_is_never_reachable() -> None:
    registry = GraphMcpExecutionRegistry()
    dispatcher = GraphMcpDispatcher(registry)
    transport = ASGITransport(app=dispatcher)
    async with AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        resp = await client.get("/mcp-graph/never-registered/sse")
    assert resp.status_code == 404


@asynccontextmanager
async def _streamable_session(
    transport: ASGITransport, url: str, bearer: str
) -> AsyncIterator[ClientSession]:
    async with (
        AsyncClient(transport=transport, headers={"Authorization": f"Bearer {bearer}"}) as http,
        streamable_http_client(url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


@pytest.mark.graph_qualification
async def test_streamable_graph_scopes_authorize_only_their_own_tools_and_requests() -> None:
    app = create_app(db_path=":memory:", auth_disabled=False)
    registry: GraphMcpExecutionRegistry = app.state.graph_mcp_registry
    origin = "http://localhost:8000"
    transport = ASGITransport(app=app)
    patches: list[dict[str, Any]] = []
    grades: list[tuple[str, str]] = []

    async def submit_patch(patch: dict[str, Any]) -> str:
        patches.append(patch)
        return "graph patch accepted"

    async def grade(req_id: str, value: str, _reason: str | None) -> None:
        grades.append((req_id, value))

    planner = build_graph_mcp_server(submit_patch, None, allowed_tools=["submit_graph_patch"])
    verifier = build_graph_mcp_server(submit_patch, grade, allowed_tools=[])
    patch = {"patch_id": "one", "base_graph_position": 2, "ops": []}
    async with AsyncClient(transport=transport, base_url=origin) as http:
        async with registry.serve("planner", planner, streamable_http=True) as (path, bearer):
            assert bearer is not None
            headers = {"Authorization": f"Bearer {bearer}"}
            assert (await http.post(path, json={})).status_code == 401
            duplicate_mount = "/mcp-graph" + path
            assert (await http.post(duplicate_mount, headers=headers, json={})).status_code == 401
            assert (await http.get("/api/routines", headers=headers)).status_code == 401
            async with _streamable_session(transport, origin + path, bearer) as planner_session:
                assert [t.name for t in (await planner_session.list_tools()).tools] == [
                    "submit_graph_patch"
                ]
                assert (await planner_session.call_tool("graph_grade", {})).isError
                async with registry.serve("verifier", verifier, streamable_http=True) as (
                    other,
                    key,
                ):
                    assert key is not None and key != bearer
                    assert (await http.post(other, headers=headers, json={})).status_code == 401
                    async with _streamable_session(
                        transport, origin + other, key
                    ) as verifier_session:
                        assert [t.name for t in (await verifier_session.list_tools()).tools] == [
                            "graph_grade"
                        ]
                        assert (
                            await verifier_session.call_tool("submit_graph_patch", patch)
                        ).isError
                        graded = await verifier_session.call_tool(
                            "graph_grade", {"req_id": "R1", "grade": "A"}
                        )
                        assert not graded.isError
                result = await planner_session.call_tool("submit_graph_patch", patch)
                assert not result.isError
                assert result.content[0].type == "text"
                assert result.content[0].text == "graph patch accepted"
            assert patches == [patch]
            assert grades == [("R1", "A")]
            assert (
                await http.post(other, headers={"Authorization": f"Bearer {key}"}, json={})
            ).status_code == 401
        assert (await http.post(path, headers=headers, json={})).status_code == 401
        operator = {"Authorization": f"Bearer {create_token(app.state.auth_config)}"}
        assert (await http.post(path, headers=operator, json={})).status_code == 404
    await app.state.engine.dispose()
