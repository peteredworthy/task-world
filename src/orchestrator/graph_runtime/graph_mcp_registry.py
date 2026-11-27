"""In-memory registry of live per-execution graph MCP ASGI apps.

Populated by ``GraphDispatchExecutor`` for the lifetime of one runner's
graph-node execution and read by ``api.mcp.graph_dispatcher`` to forward
incoming HTTP requests to the right execution's tool handlers. Deliberately
framework-free (no Starlette/FastAPI imports) so ``graph_runtime`` stays
decoupled from the web layer.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


@dataclass(frozen=True)
class _RegisteredApp:
    app: Any
    bearer: bytes | None = field(default=None, repr=False)


class GraphMcpExecutionRegistry:
    """Maps an unguessable per-execution token to its live ASGI MCP app."""

    def __init__(self, *, require_auth: bool = False) -> None:
        self._apps: dict[str, _RegisteredApp] = {}
        self._require_auth = require_auth

    def register(self, token: str, asgi_app: Any) -> None:
        self._apps[token] = _RegisteredApp(asgi_app)

    def unregister(self, token: str) -> None:
        self._apps.pop(token, None)

    def get(self, token: str) -> Any | None:
        registration = self._apps.get(token)
        return registration.app if registration is not None else None

    def accepts_bearer(self, token: str, bearer: str) -> bool:
        registration = self._apps.get(token)
        return (
            registration is not None
            and registration.bearer is not None
            and secrets.compare_digest(registration.bearer, bearer.encode("utf-8"))
        )

    @asynccontextmanager
    async def serve(
        self, token: str, server: FastMCP, *, streamable_http: bool
    ) -> AsyncIterator[tuple[str, str | None]]:
        """Publish the endpoint after startup and revoke it before transport shutdown."""
        lifetime = AsyncExitStack()
        try:
            if streamable_http:
                app = server.streamable_http_app()
                await lifetime.enter_async_context(server.session_manager.run())
                path = server.settings.streamable_http_path
            else:
                app = server.sse_app(mount_path="/")
                path = server.settings.sse_path
            bearer = secrets.token_urlsafe(32) if self._require_auth and streamable_http else None
            if token in self._apps:
                raise ValueError("graph MCP execution token is already registered")
            self._apps[token] = _RegisteredApp(app, bearer.encode("ascii") if bearer else None)
            lifetime.callback(self.unregister, token)
            yield f"/mcp-graph/{token}{path}", bearer
        finally:
            # The SDK task group owns transport failures. Its normal shutdown
            # must preserve the runner's original typed exception for recovery.
            await lifetime.aclose()
