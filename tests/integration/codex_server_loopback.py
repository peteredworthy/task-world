"""A scripted model for the installed `codex app-server`.

The Codex server runner's LM Studio provider sends inference through the
Orchestrator's own bridge (`/api/agent-runners/lmstudio-codex`). A test points
that bridge at this model. A real `codex app-server` process then runs real
shell commands in the run's worktree and calls the real graph tools, while
every model reply comes from a per-conversation script.

Each conversation (one Codex thread, so one node execution) gets its steps from
the test's script when it starts. The model replies with one step per request:
a shell command, a tool call, or killing the app-server process. After the last
step it ends the turn with a short message.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import json
import signal
import time
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import psutil

Role = Literal["worker", "verifier", "escalation_planner", "planner"]
_CALL_PREFIX = "call_scripted_"


@dataclass(frozen=True)
class Shell:
    """Run `cmd` through Codex's `exec_command` tool, in the worktree."""

    cmd: str


@dataclass(frozen=True)
class Call:
    """Call a tool Codex offers, such as `submit` or `grade`."""

    name: str
    arguments: dict[str, Any] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class Kill:
    """SIGKILL the `codex app-server` process while it waits for this reply."""


Step = Shell | Call | Kill


@dataclass
class Conversation:
    """One Codex thread, as the model sees it."""

    key: str
    role: Role
    number: int
    prompt: str
    tool_names: list[str]
    tool_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=lambda: [])
    tool_outputs: dict[str, str] = field(default_factory=lambda: {})
    # Wall-clock time (epoch seconds) when the model was asked for step N.
    request_times: dict[int, float] = field(default_factory=lambda: {})


Script = Callable[[Conversation], Sequence[Step]]


class ScriptedCodexModel:
    model = "loopback-scripted"

    def __init__(self, script: Script) -> None:
        self._script = script
        self.conversations: list[Conversation] = []
        self._by_key: dict[str, Conversation] = {}
        self.killed_pids: list[int] = []

    def install(self, app: FastAPI, base_url: str) -> None:
        app.state.lmstudio_base_url = f"{base_url}/scripted-model"
        app.state.codex_models_fn = lambda: [self.model]
        app.get("/scripted-model/v1/models")(self._models)
        app.get("/scripted-model/api/v1/models")(self._loaded_models)
        app.post("/scripted-model/v1/responses")(self._responses)

    def runner_config(self) -> dict[str, Any]:
        return {"model": self.model, "local_provider": "lmstudio", "reasoning_effort": "low"}

    def of_role(self, role: Role) -> list[Conversation]:
        return [conversation for conversation in self.conversations if conversation.role == role]

    async def _models(self) -> JSONResponse:
        return JSONResponse({"object": "list", "data": [{"id": self.model, "object": "model"}]})

    async def _loaded_models(self) -> JSONResponse:
        return JSONResponse(
            {"models": [{"key": self.model, "loaded_instances": [{"id": self.model}]}]}
        )

    async def _responses(self, request: Request) -> Response:
        body = await request.json()
        conversation = self._conversation(body)
        issued = 0
        for item in body["input"]:
            call_id = str(item.get("call_id", ""))
            if item.get("type") == "function_call" and call_id.startswith(_CALL_PREFIX):
                issued += 1
            if item.get("type") == "function_call_output" and call_id.startswith(_CALL_PREFIX):
                conversation.tool_outputs[call_id] = _output_text(item.get("output"))
        conversation.request_times.setdefault(issued, time.time())
        response_id = f"resp_{conversation.key}_{issued}"
        if issued >= len(conversation.steps):
            return _stream(response_id, [_message("Done.")])
        step = conversation.steps[issued]
        if isinstance(step, Kill):
            self._kill_app_servers()
            return _stream(response_id, [_message("Killed.")])
        call_id = f"{_CALL_PREFIX}{conversation.key}_{issued}"
        if isinstance(step, Shell):
            name, arguments = "exec_command", {"cmd": step.cmd}
        else:
            name, arguments = step.name, step.arguments
        item = {
            "type": "function_call",
            "id": f"fc_{call_id}",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        }
        return _stream(response_id, [item])

    def _conversation(self, body: dict[str, Any]) -> Conversation:
        key = str(body.get("prompt_cache_key") or body["client_metadata"]["thread_id"])
        existing = self._by_key.get(key)
        if existing is not None:
            return existing
        tools = [tool for tool in body.get("tools", []) if tool.get("type") == "function"]
        names = [str(tool["name"]) for tool in tools]
        role = _role(tools)
        prompt = next(
            _content_text(item)
            for item in reversed(body["input"])
            if item.get("type") == "message" and item.get("role") == "user"
        )
        conversation = Conversation(
            key=key,
            role=role,
            number=len(self.of_role(role)) + 1,
            prompt=prompt,
            tool_names=names,
            tool_schemas={t["name"]: t.get("parameters", {}) for t in tools},
        )
        conversation.steps = list(self._script(conversation))
        self.conversations.append(conversation)
        self._by_key[key] = conversation
        return conversation

    def _kill_app_servers(self) -> None:
        for child in psutil.Process().children(recursive=True):
            try:
                command = child.cmdline()
            except psutil.Error:
                continue
            if "app-server" in command and any(part.endswith("codex") for part in command):
                child.send_signal(signal.SIGKILL)
                self.killed_pids.append(child.pid)


def _role(tools: list[dict[str, Any]]) -> Role:
    names = {str(tool["name"]) for tool in tools}
    if "grade" in names or "graph_grade" in names:
        return "verifier"
    if "submit_graph_patch" in names:
        return "planner"
    submit = next((tool for tool in tools if tool["name"] == "submit"), None)
    if submit is not None and "recovery_plan" in json.dumps(submit.get("parameters", {})):
        return "escalation_planner"
    return "worker"


def _content_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def _output_text(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "\n".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
    return json.dumps(output)


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_scripted",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text}],
    }


def _stream(response_id: str, items: list[dict[str, Any]]) -> Response:
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}
    ]
    for index, item in enumerate(items):
        events.append({"type": "response.output_item.added", "output_index": index, "item": item})
        events.append({"type": "response.output_item.done", "output_index": index, "item": item})
    events.append(
        {
            "type": "response.completed",
            "response": {"id": response_id, "status": "completed", "output": items},
        }
    )
    return Response(
        "".join(f"data: {json.dumps(event)}\n\n" for event in events),
        media_type="text/event-stream",
    )
