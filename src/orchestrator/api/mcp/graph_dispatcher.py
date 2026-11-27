"""ASGI dispatcher forwarding /mcp-graph/{token}/... to per-execution MCP apps.

Looks up sub-apps in a ``GraphMcpExecutionRegistry`` (populated by
``GraphDispatchExecutor`` for exactly the lifetime of one graph-node
execution).
"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from orchestrator.graph_runtime import GraphMcpExecutionRegistry


def _execution_path(scope: Scope) -> tuple[str, str, str]:
    """Resolve the mount, execution token, and sub-app path for auth and dispatch."""
    path = scope["path"]
    mount = scope.get("root_path", "").rstrip("/")
    if not mount.endswith("/mcp-graph"):
        mount += "/mcp-graph"
    if path.startswith(f"{mount}/"):
        path = path[len(mount) :]
    else:
        path = path.removeprefix("/mcp-graph/")
    token, _, rest = path.strip("/").partition("/")
    return mount, token, rest


class GraphMcpDispatcher:
    """Serve per-execution graph MCP servers under ``/mcp-graph/{token}``."""

    def __init__(self, registry: GraphMcpExecutionRegistry) -> None:
        self._registry = registry

    def accepts_execution_bearer(self, scope: Scope, bearer: str) -> bool:
        _, token, rest = _execution_path(scope)
        return rest == "mcp" and self._registry.accepts_bearer(token, bearer)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            response = JSONResponse(
                status_code=404,
                content={"detail": "Graph MCP only supports HTTP transport"},
            )
            await response(scope, receive, send)
            return

        mount, token, rest = _execution_path(scope)

        sub_app = self._registry.get(token) if token else None
        if sub_app is None or not rest:
            response = JSONResponse(
                status_code=404,
                content={"detail": "Unknown or expired graph MCP execution token"},
            )
            await response(scope, receive, send)
            return

        token_root_path = f"{mount}/{token}"
        scoped_scope = dict(scope)
        if rest == "messages":
            scoped_scope["root_path"] = ""
            scoped_scope["path"] = "/messages/"
        elif rest.startswith("messages/"):
            scoped_scope["root_path"] = ""
            scoped_scope["path"] = f"/{rest}"
        else:
            scoped_scope["root_path"] = token_root_path
            scoped_scope["path"] = f"{token_root_path}/{rest}"
        await sub_app(scoped_scope, receive, send)
