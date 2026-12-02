"""A loopback Responses provider for exercising the installed Codex CLI."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI
from fastapi.responses import Response


class LoopbackPatchModel:
    """Issue one graph tool call, then record what Codex sends back to the model."""

    model = "orchestrator-loopback-planner"
    namespace_prefix = "mcp__orchestrator_graph_"
    call_id = "call_graph_patch"

    def __init__(self, patch: dict[str, Any]) -> None:
        self.patch = patch
        self.models_requested: list[str] = []
        self.graph_tool_lists: list[list[str]] = []
        self.tool_results: list[Any] = []

    def list_models(self) -> list[str]:
        return [self.model]

    def install(self, app: FastAPI, base_url: str) -> None:
        del base_url
        app.state.codex_models_fn = self.list_models
        app.post("/model/responses")(self.responses)

    def runner_config(self, base_url: str) -> dict[str, Any]:
        return {
            "command": "codex",
            "model": self.model,
            "args": [
                "exec",
                # Start from the saved preset used by older Orchestrator runs.
                "--full-auto",
                "--json",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--disable",
                "apps",
                "-c",
                'model_provider="loopback"',
                "-c",
                'model_providers.loopback={name="Loopback",'
                f'base_url="{base_url}/model",wire_api="responses",'
                "requires_openai_auth=false,supports_websockets=false,"
                "request_max_retries=0,stream_max_retries=0}",
            ],
        }

    async def responses(self, body: dict[str, Any]) -> Response:
        self.models_requested.append(body["model"])
        graph_namespaces = [
            namespace
            for namespace in body["tools"]
            if namespace.get("type") == "namespace"
            and namespace["name"].startswith(self.namespace_prefix)
            and any(tool["name"] == "submit_graph_patch" for tool in namespace["tools"])
        ]
        self.graph_tool_lists.append(
            [tool["name"] for namespace in graph_namespaces for tool in namespace["tools"]]
        )
        self.tool_results.extend(
            item["output"]
            for item in body["input"]
            if item.get("type") == "function_call_output" and item.get("call_id") == self.call_id
        )
        if len(self.models_requested) == 1 and len(graph_namespaces) == 1:
            item = {
                "type": "function_call",
                "id": "fc_graph_patch",
                "call_id": self.call_id,
                "namespace": graph_namespaces[0]["name"],
                "name": "submit_graph_patch",
                "arguments": json.dumps(self.patch),
            }
        else:
            item = {
                "type": "message",
                "id": "msg_finished",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "Finished."}],
            }
        response_id = f"resp_{len(self.models_requested)}"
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
