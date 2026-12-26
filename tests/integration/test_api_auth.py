"""Integration tests for API authentication."""

from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from orchestrator.api.app import create_app
from orchestrator.api.auth import AuthConfig, create_token
from orchestrator.db import init_db


@pytest.fixture
async def client_no_auth() -> AsyncGenerator[AsyncClient, None]:
    """Client with auth disabled (default)."""
    app = create_app(db_path=":memory:", routine_dirs=[])
    await init_db(app.state.engine)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


@pytest.fixture
def auth_config() -> AuthConfig:
    """Auth config with a known secret for testing."""
    return AuthConfig(auth_disabled=False, jwt_secret="integration-test-secret")


@pytest.fixture
def valid_token(auth_config: AuthConfig) -> str:
    return create_token(auth_config)


@pytest.fixture
async def client_auth(auth_config: AuthConfig) -> AsyncGenerator[AsyncClient, None]:
    """Client with auth enabled and a known secret."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
        routine_dirs=[],
    )
    await init_db(app.state.engine)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


async def test_auth_disabled_allows_all(client_no_auth: AsyncClient) -> None:
    """With default config (auth disabled), requests need no token."""
    response = await client_no_auth.get("/api/routines")
    assert response.status_code == 200


async def test_auth_enabled_rejects_missing_token(client_auth: AsyncClient) -> None:
    """When auth is enabled, requests without a token get 401."""
    response = await client_auth.get("/api/routines")
    assert response.status_code == 401


async def test_auth_enabled_accepts_valid_token(client_auth: AsyncClient, valid_token: str) -> None:
    """When auth is enabled, a valid Bearer token grants access."""
    response = await client_auth.get(
        "/api/routines",
        headers={"Authorization": f"Bearer {valid_token}"},
    )
    assert response.status_code == 200


async def test_auth_enabled_rejects_invalid_token(client_auth: AsyncClient) -> None:
    """When auth is enabled, an invalid token gets 401."""
    response = await client_auth.get(
        "/api/routines",
        headers={"Authorization": "Bearer invalid-token-here"},
    )
    assert response.status_code == 401


async def test_health_endpoint_no_auth_required(client_auth: AsyncClient) -> None:
    """Health endpoint should work without auth even when auth is enabled."""
    response = await client_auth.get("/health")
    assert response.status_code == 200


def test_websocket_auth_with_query_param(auth_config: AuthConfig, valid_token: str) -> None:
    """WebSocket connects when valid token is provided as query parameter."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
    )
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/runs/run-1?token={valid_token}"):
            pass  # Connection established successfully


def test_websocket_auth_rejects_bad_token(auth_config: AuthConfig) -> None:
    """WebSocket rejects connection with invalid token."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
    )
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/runs/run-1?token=bad-token"):
                pass


async def test_graph_mcp_auth_rejects_no_token(auth_config: AuthConfig) -> None:
    """Graph MCP endpoint rejects requests without a token when auth is enabled."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
    )
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/mcp-graph/unknown/sse")
        assert response.status_code == 401


async def test_graph_mcp_auth_with_bearer(auth_config: AuthConfig, valid_token: str) -> None:
    """Graph MCP auth lets a valid token reach the dispatcher."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
    )
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.post(
            "/mcp-graph/unknown/messages/",
            headers={"Authorization": f"Bearer {valid_token}"},
            content="{}",
        )
        assert response.status_code == 404


async def test_graph_mcp_auth_rejects_invalid_token(auth_config: AuthConfig) -> None:
    """Graph MCP auth middleware rejects invalid Bearer token."""
    app = create_app(
        db_path=":memory:",
        auth_disabled=False,
        jwt_secret=auth_config.jwt_secret,
    )
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.post(
            "/mcp-graph/unknown/messages/",
            headers={"Authorization": "Bearer bad-token"},
            content="{}",
        )
        assert response.status_code == 401


async def test_lmstudio_bridge_admits_local_runners_without_a_token(
    client_auth: AsyncClient,
) -> None:
    """Codex sends no API token to the bridge; a local client still reaches it.

    An unsupported bridge path answers 404 from the handler itself, so the
    request got past auth without calling LM Studio.
    """
    response = await client_auth.get("/api/agent-runners/lmstudio-codex/unsupported")
    assert response.status_code == 404
    assert response.json()["detail"] == "Unsupported LM Studio Codex compatibility endpoint"


async def test_lmstudio_bridge_refuses_clients_on_other_hosts() -> None:
    """Even served without auth, as scripts/serve.py serves it."""
    app = create_app(db_path=":memory:", routine_dirs=[])
    await init_db(app.state.engine)
    transport = ASGITransport(app=app, client=("203.0.113.7", 40000))  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/agent-runners/lmstudio-codex/v1/models")
    await app.state.engine.dispose()
    assert response.status_code == 403


async def test_other_agent_runner_routes_still_need_a_token(client_auth: AsyncClient) -> None:
    response = await client_auth.get("/api/agent-runners")
    assert response.status_code == 401
