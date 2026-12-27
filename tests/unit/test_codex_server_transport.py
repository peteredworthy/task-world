"""Tests for CodexServerAgent JSON-RPC stdio transport implementation.

Exercises the execute() notification loop using an injected fake transport.
No real Codex process is started — dependency injection only (no mocking).

The fake transport implements the real JSON-RPC 2.0 protocol shape documented
in docs/codex-server-transport/api-contract.md:
  - Responses carry an ``id`` matching the outgoing request.
  - Notifications carry a ``method`` but no ``id``.
  - Tool calls arrive as ``item/tool/call`` server requests (have both ``method`` and ``id``).
  - Agent text arrives as ``item/agentMessage/delta`` notifications (``params.delta`` string).
  - Terminal state is signalled by ``turn/completed``.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from orchestrator.git import WorktreeCommitError
from orchestrator.graph_runtime.dispatch import _AgentExecutionSession
from orchestrator.config import ChecklistStatus, MCPServerConfig, RoutineConfig, StepConfig
from orchestrator.runners import (
    AgentNotAvailableError,
    AgentExecutionError,
    CodexServerAgent,
    ExecutionContext,
    ExecutionResult,
    RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    RealStdioTransport,
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    SubmissionOutputContract,
    SubmissionRejectedError,
    SubmissionRejectionEvidence,
    SubmissionRepairExhaustedError,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseRequest,
)
from orchestrator.graph import (
    batch_decision_schema,
    FakeClock,
    ReliablePlanEvaluationConfig,
    SequentialIdGenerator,
    compile_routine,
)

# ---------------------------------------------------------------------------
# Fake transport
# ---------------------------------------------------------------------------


class _FakeStdioTransport:
    """Real fake transport implementing ``JsonRpcTransport`` for test injection.

    Constructed with a list of messages to return in order from ``recv()``.
    Outgoing ``send()`` calls are recorded in ``sent`` for assertion.

    No mocking — this is a real object using asyncio queues.
    """

    def __init__(self, recv_sequence: list[dict[str, Any]]) -> None:
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for msg in recv_sequence:
            self._queue.put_nowait(msg)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def recv(self) -> dict[str, Any]:
        return await self._queue.get()

    async def close(self) -> None:
        self.closed = True


class _FailingStdioTransport:
    """Fake transport whose first send() raises OSError (simulates spawn failure)."""

    async def send(self, message: dict[str, Any]) -> None:
        raise OSError("codex app-server process failed to start")

    async def recv(self) -> dict[str, Any]:
        raise OSError("not connected")

    async def close(self) -> None:
        pass


class _AckFailingStdioTransport(_FakeStdioTransport):
    """Transport that loses one server-request response after durable staging."""

    def __init__(self, recv_sequence: list[dict[str, Any]], request_id: int) -> None:
        super().__init__(recv_sequence)
        self._request_id = request_id
        self.failed_responses: list[dict[str, Any]] = []

    async def send(self, message: dict[str, Any]) -> None:
        if message.get("id") == self._request_id and "result" in message:
            self.failed_responses.append(message)
            raise BrokenPipeError("response pipe closed")
        await super().send(message)


class _LostCloseAckTransport(_FakeStdioTransport):
    """Records an interrupt write but loses its acknowledgement."""

    def __init__(self, recv_sequence: list[dict[str, Any]]) -> None:
        super().__init__(recv_sequence)
        self.close_writes = 0

    async def send(self, message: dict[str, Any]) -> None:
        if message.get("method") == "turn/interrupt":
            self.close_writes += 1
            self.sent.append(message)
            raise OSError("interrupt write acknowledgement was lost")
        await super().send(message)


class _GatedCloseTransport(_FakeStdioTransport):
    """Hold an interrupt write open so concurrent duplicate requests overlap."""

    def __init__(self, recv_sequence: list[dict[str, Any]]) -> None:
        super().__init__(recv_sequence)
        self.close_write_started = asyncio.Event()
        self.release_close_write = asyncio.Event()
        self.close_writes = 0

    async def send(self, message: dict[str, Any]) -> None:
        if message.get("method") == "turn/interrupt":
            self.close_writes += 1
            self.close_write_started.set()
            await self.release_close_write.wait()
        await super().send(message)


class _ChunkedFakeStdout:
    """In-memory async stream that returns bytes in fixed-size chunks."""

    def __init__(self, payload: bytes, chunk_size: int = 1024) -> None:
        self._payload = payload
        self._chunk_size = chunk_size
        self._offset = 0

    async def read(self, n: int = 1024) -> bytes:
        if self._offset >= len(self._payload):
            return b""
        read_size = max(1, min(n, self._chunk_size))
        chunk = self._payload[self._offset : self._offset + read_size]
        self._offset += len(chunk)
        return chunk


class _ChunkedFakeProcess:
    """Process shim exposing only ``stdout`` for transport recv-path tests."""

    def __init__(self, payload: bytes, chunk_size: int = 1024) -> None:
        self.stdout = _ChunkedFakeStdout(payload, chunk_size=chunk_size)


class _RecordingFakeStdin:
    """Minimal async stdin used by the real transport's send path."""

    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self.closed = False

    def write(self, line: bytes) -> None:
        self.lines.append(line)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class _DiagnosticFakeProcess:
    """Concrete process-shaped fake for a real transport EOF diagnostic."""

    def __init__(self, stdout_payload: bytes, stderr_payload: bytes) -> None:
        self.stdin = _RecordingFakeStdin()
        self.stdout = _ChunkedFakeStdout(stdout_payload)
        self.stderr = _ChunkedFakeStdout(stderr_payload)
        self.pid = 4242
        self.returncode = 17

    def terminate(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ctx(
    mcp_servers: list[MCPServerConfig] | None = None,
    *,
    graph_patch_callback: Any | None = None,
    node_kind: str | None = None,
    node_role: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        run_id="run-transport-test",
        task_id="task-transport-test",
        working_dir="/tmp/transport-test",
        prompt="Test the transport.",
        requirements=["R-01: implement polling", "R-02: route events"],
        mcp_servers=mcp_servers,
        graph_patch_callback=graph_patch_callback,
        node_kind=node_kind,
        node_role=node_role,
    )


async def _noop_checklist(req_id: str, status: ChecklistStatus, note: str | None) -> None:
    pass


async def _noop_submit() -> None:
    pass


async def _noop_grade(req_id: str, grade: str, reason: str | None) -> None:
    pass


def _initialize_response(req_id: int = 1) -> dict[str, Any]:
    """Standard initialize response."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"userAgent": "test/1.0.0"},
    }


def _thread_start_response(req_id: int = 2) -> dict[str, Any]:
    """Standard thread/start response."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "thread": {
                "id": "thr_test001",
                "preview": "",
                "modelProvider": "openai",
                "createdAt": 0,
            }
        },
    }


def _turn_start_response(req_id: int = 3) -> dict[str, Any]:
    """Standard turn/start response."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "turn": {
                "id": "turn_test001",
                "status": "inProgress",
                "items": [],
                "error": None,
            }
        },
    }


def _turn_completed(
    status: str = "completed",
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """turn/completed notification with optional usage data."""
    turn: dict[str, Any] = {
        "id": "turn_test001",
        "status": status,
        "items": [],
        "error": None,
    }
    if usage is not None:
        turn["usage"] = usage
    return {
        "jsonrpc": "2.0",
        "method": "turn/completed",
        "params": {"turn": turn},
    }


def _item_completed(
    item_type: str = "shellCommand",
    item_id: str = "item_001",
) -> dict[str, Any]:
    """item/completed notification for action counting."""
    return {
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {
            "item": {
                "id": item_id,
                "type": item_type,
            }
        },
    }


def _tool_call_request(
    tool_name: str,
    args: dict[str, Any],
    req_id: int = 10,
) -> dict[str, Any]:
    """item/tool/call server request (has both ``method`` and ``id``)."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "item/tool/call",
        "params": {"tool": tool_name, "arguments": args},
    }


def _tool_call_started_notification(
    tool_name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """item/started notification in v2 notification-style format."""
    return {
        "jsonrpc": "2.0",
        "method": "item/started",
        "params": {"item": {"type": "mcpToolCall", "tool": tool_name, "arguments": args}},
    }


def _agent_message_delta(text: str, item_id: str = "item_msg_001") -> dict[str, Any]:
    """item/agentMessage/delta notification (``params.delta`` is a plain string)."""
    return {
        "jsonrpc": "2.0",
        "method": "item/agentMessage/delta",
        "params": {"delta": text},
    }


def _make_agent(
    notifications: list[dict[str, Any]],
    *,
    local_provider: str = "openai",
    transport_class: type[_FakeStdioTransport] = _FakeStdioTransport,
) -> tuple[CodexServerAgent, _FakeStdioTransport]:
    """Return (agent, transport) with an injected fake transport.

    The recv_sequence contains: initialize response, thread/start response,
    turn/start response, then the provided notifications.  The agent is
    constructed with ``api_key=None`` so no account/login/start step is
    attempted.
    """
    recv_sequence: list[dict[str, Any]] = [
        _initialize_response(req_id=1),
        _thread_start_response(req_id=2),
        _turn_start_response(req_id=3),
        *notifications,
    ]
    transport = transport_class(recv_sequence)
    agent = CodexServerAgent(
        api_key=None,
        local_provider=local_provider,
        _transport=transport,
        _environ={},
    )
    return agent, transport


def _decision_submission_contract() -> SubmissionContract:
    return SubmissionContract(
        interaction_contract="decision-v1",
        outputs=(
            SubmissionOutputContract(
                port="decision",
                schema_name="BatchDecision",
                semantic_role="batch_decision",
                content_json_schema=batch_decision_schema(),
            ),
        ),
    )


def test_codex_runtime_observation_capability_matches_transport_ownership() -> None:
    production = CodexServerAgent(api_key=None, _environ={})
    injected, _ = _make_agent([])

    assert production.info.runtime_observation.mode == "host_process"
    assert injected.info.runtime_observation.mode == "unsupported"


# ---------------------------------------------------------------------------
# 1. Protocol handshake: thread/start and turn/start are sent
# ---------------------------------------------------------------------------


async def test_execute_sends_thread_start_request() -> None:
    """execute() sends a thread/start JSON-RPC request to the transport."""
    agent, transport = _make_agent([_turn_completed()])

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    methods = [msg.get("method") for msg in transport.sent]
    assert "thread/start" in methods


async def test_reliable_plan_compiled_routine_sends_required_dynamic_tools() -> None:
    requested = ["submit_graph_patch", *RELIABLE_PLAN_REQUIRED_TOOL_NAMES]
    routine = RoutineConfig(
        id="reliable-plan-production-packet",
        name="Reliable Plan Production Packet",
        steps=[
            StepConfig(
                id="S-01",
                kind="planner",
                title="Plan",
                available_tools=requested,
            )
        ],
    )
    evaluation = ReliablePlanEvaluationConfig.model_validate_json(
        Path("tests/fixtures/graph/reliable_plan_fff4f6b7.json").read_text()
    )
    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="run-reliable-packet",
        run_config={
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
            "reliable_plan_selected_runner_type": "codex_server",
            "reliable_plan_model_assignments": evaluation.luna_arm.model_dump(mode="json"),
        },
    )
    planner = next(
        event.payload
        for event in events
        if event.event_type == "node_created" and event.payload.get("node_id") == "planner-s-01"
    )
    context = ExecutionContext(
        run_id="run-reliable-packet",
        task_id="planner-s-01",
        working_dir="/tmp/reliable-plan-packet",
        prompt="Plan the reliable execution graph.",
        requirements=[],
        node_kind=str(planner["kind"]),
        node_role=str(planner["role"]),
        available_tools=cast(list[str], planner["available_tools"]),
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    )
    agent, transport = _make_agent([_turn_completed()], local_provider="lmstudio")

    await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    thread_start = next(
        message for message in transport.sent if message.get("method") == "thread/start"
    )
    specs = thread_start["params"]["dynamicTools"]
    reliable_specs = [spec for spec in specs if spec["name"] in RELIABLE_PLAN_REQUIRED_TOOL_NAMES]
    assert [spec["name"] for spec in reliable_specs] == list(RELIABLE_PLAN_REQUIRED_TOOL_NAMES)
    assert all(spec["inputSchema"]["type"] == "object" for spec in reliable_specs)
    assert all(spec["inputSchema"]["required"] for spec in reliable_specs)


async def test_execute_sends_turn_start_with_prompt(caplog: pytest.LogCaptureFixture) -> None:
    """The receipt links the runner input to the text actually sent to Codex."""
    agent, transport = _make_agent([_turn_completed()])
    context = _ctx()
    context.execution_id = "exec-transport"
    context.prompt = "Test the transport. Δ"
    caplog.set_level("INFO", logger="orchestrator.runners.agents.codex.agent")

    result = await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    turn_starts = [m for m in transport.sent if m.get("method") == "turn/start"]
    assert turn_starts, "No turn/start message was sent"
    input_items = turn_starts[0].get("params", {}).get("input", [])
    text_items = [item["text"] for item in input_items if item.get("type") == "text"]
    (sent_prompt,) = text_items
    assert context.prompt in sent_prompt
    assert context.prompt != sent_prompt
    (receipt,) = [
        json.loads(message.removeprefix("codex_turn_acknowledged "))
        for message in caplog.messages
        if message.startswith("codex_turn_acknowledged ")
    ]
    assert receipt["execution_id"] == context.execution_id
    assert receipt["run_id"] == context.run_id
    assert receipt["thread_id"] == "thr_test001"
    assert receipt["turn_id"] == "turn_test001"
    assert receipt["runner_prompt_sha256"] == sha256(context.prompt.encode()).hexdigest()
    assert receipt["turn_prompt_sha256"] == sha256(sent_prompt.encode()).hexdigest()
    assert result.agent_metadata["codex_turn_acknowledged"] == receipt
    assert "Test the transport" not in caplog.text


@pytest.mark.parametrize("turn_id", [None, "", " ", 23])
async def test_no_delivery_receipt_without_turn_id(
    turn_id: object, caplog: pytest.LogCaptureFixture
) -> None:
    response = _turn_start_response()
    response["result"]["turn"]["id"] = turn_id
    transport = _FakeStdioTransport(
        [_initialize_response(), _thread_start_response(), response, _turn_completed()]
    )
    agent = CodexServerAgent(_transport=transport, _environ={})
    caplog.set_level("INFO", logger="orchestrator.runners.agents.codex.agent")
    with pytest.raises(AgentExecutionError, match="turn id"):
        await agent.execute(
            context=_ctx(), on_checklist_update=_noop_checklist, on_submit=_noop_submit
        )
    assert "codex_turn_acknowledged" not in caplog.text


# ---------------------------------------------------------------------------
# 2. Tool-call routing
# ---------------------------------------------------------------------------


async def test_execute_routes_tool_call_update_checklist_to_callback() -> None:
    """An item/tool/call for update_checklist fires the checklist callback."""
    notifications = [
        _tool_call_request(
            "update_checklist", {"req_id": "R-01", "status": "done", "note": "completed"}
        ),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    received: list[tuple[str, ChecklistStatus, str | None]] = []

    async def capture_checklist(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        received.append((req_id, status, note))

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=capture_checklist,
        on_submit=_noop_submit,
    )

    assert received == [("R-01", ChecklistStatus.DONE, "completed")]
    assert isinstance(result, ExecutionResult)


async def test_execute_routes_tool_call_submit_to_callback() -> None:
    """An item/tool/call for submit fires the submit callback."""
    notifications = [
        _tool_call_request("submit", {}),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    submitted: list[bool] = []

    async def capture_submit() -> None:
        submitted.append(True)

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=capture_submit,
    )

    assert submitted == [True]


async def test_execute_routes_submit_graph_patch_to_callback_with_feedback() -> None:
    notifications = [
        _tool_call_request(
            "submit_graph_patch",
            {
                "patch_id": "patch-1",
                "base_graph_position": 4,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
            },
            req_id=12,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications, local_provider="lmstudio")
    received: list[dict[str, Any]] = []

    async def capture_patch(payload: dict[str, Any]) -> str:
        received.append(payload)
        return "graph patch patch-1 accepted"

    await agent.execute(
        context=_ctx(
            graph_patch_callback=capture_patch,
            node_kind="planner",
            node_role="planner",
        ),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert received == [
        {
            "patch_id": "patch-1",
            "base_graph_position": 4,
            "ops": [{"op": "create_node", "node": {"node_id": "worker-2"}}],
        }
    ]
    responses = [m for m in transport.sent if m.get("id") == 12 and "result" in m]
    assert responses[-1]["result"]["contentItems"] == [
        {"type": "inputText", "text": "graph patch patch-1 accepted"}
    ]
    thread_start = next(
        message for message in transport.sent if message.get("method") == "thread/start"
    )
    submit_graph_patch = next(
        tool
        for tool in thread_start["params"]["dynamicTools"]
        if tool["name"] == "submit_graph_patch"
    )
    raw_op_schema = submit_graph_patch["inputSchema"]["properties"]["ops"]["items"]
    assert raw_op_schema["additionalProperties"] is False
    assert set(raw_op_schema["properties"]) >= {
        "op",
        "node",
        "accepted_record_selector",
        "resource_claims",
    }
    assert raw_op_schema["properties"]["node"]["anyOf"][0] == {"type": "object"}
    claims = raw_op_schema["properties"]["resource_claims"]["anyOf"][0]["items"]
    assert claims["additionalProperties"] is False
    assert claims["required"] == ["mode", "scope"]


async def test_codex_dynamic_patch_tool_rechecks_retired_execution_admission() -> None:
    notifications = [
        _tool_call_request(
            "submit_graph_patch",
            {
                "patch_id": "retired-patch",
                "base_graph_position": 4,
                "ops": [{"op": "create_node", "node": {"node_id": "retired-worker"}}],
            },
            req_id=13,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications, local_provider="lmstudio")
    mutations: list[dict[str, Any]] = []

    async def deny_retired(_operation: str) -> None:
        raise ValueError("active lease identity mismatch")

    async def patch_handler(payload: dict[str, Any]) -> str:
        mutations.append(payload)
        return "accepted"

    async def clarification(*_args: Any) -> str:
        return "pending"

    session = _AgentExecutionSession(
        context=object(),
        runner=object(),
        managed=True,
        execution_task=None,
        request_clarification=clarification,
        on_agent_output=None,
        admission_check=deny_retired,
        submit_graph_patch_handler=patch_handler,
    )
    result = await agent.execute(
        context=_ctx(
            graph_patch_callback=session.on_submit_graph_patch,
            node_kind="planner",
            node_role="planner",
        ),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    response = next(message for message in transport.sent if message.get("id") == 13)
    assert response["result"]["success"] is False
    assert response["result"]["contentItems"][0]["text"] == "active lease identity mismatch"
    assert mutations == []
    assert result.success


async def test_execute_routes_item_started_submit_graph_patch_to_callback() -> None:
    """Legacy item/started notifications also route submit_graph_patch to callback."""
    notifications = [
        _tool_call_started_notification(
            "submit_graph_patch",
            {
                "patch_id": "patch-legacy",
                "base_graph_position": 6,
                "ops": [{"op": "create_node", "node": {"node_id": "worker-legacy"}}],
            },
        ),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    received: list[dict[str, Any]] = []

    async def capture_patch(payload: dict[str, Any]) -> str:
        received.append(payload)
        return "legacy patch patch-legacy accepted"

    await agent.execute(
        context=_ctx(
            graph_patch_callback=capture_patch,
            node_kind="planner",
            node_role="planner",
        ),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert received == [
        {
            "patch_id": "patch-legacy",
            "base_graph_position": 6,
            "ops": [{"op": "create_node", "node": {"node_id": "worker-legacy"}}],
        }
    ]


async def test_execute_routes_tool_call_grade_to_callback_in_verifier_phase() -> None:
    """An item/tool/call for grade fires the grade callback in verifier phase."""
    notifications = [
        _tool_call_request("grade", {"req_id": "R-01", "grade": "A", "grade_reason": "Excellent"}),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    grades: list[tuple[str, str, str | None]] = []

    async def capture_grade(req_id: str, grade: str, reason: str | None) -> None:
        grades.append((req_id, grade, reason))

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
        on_grade=capture_grade,
    )

    assert grades == [("R-01", "A", "Excellent")]


async def test_execute_rejects_dynamic_grade_without_callback() -> None:
    notifications = [
        _tool_call_request("grade", {"req_id": "R-01", "grade": "A"}, 19),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.success is True
    response = next(sent for sent in transport.sent if sent.get("id") == 19)
    assert response["result"]["success"] is False
    assert response["result"]["contentItems"][0]["text"] == (
        "grade is not registered for this session"
    )


async def test_execute_keeps_session_alive_when_submit_callback_is_rejected() -> None:
    notifications = [
        _tool_call_request("submit", {}, 10),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)

    async def rejected_submit() -> None:
        raise ValueError("submit callback rejected: verification record at index 0 missing grades")

    result = await agent.execute(
        context=_ctx(node_kind="verifier"),
        on_checklist_update=_noop_checklist,
        on_submit=rejected_submit,
        on_grade=_noop_grade,
    )

    assert result.success is True
    tool_response = next(sent for sent in transport.sent if sent.get("id") == 10)
    assert tool_response["result"]["success"] is False
    assert (
        tool_response["result"]["contentItems"][0]["text"]
        == "submit callback rejected: verification record at index 0 missing grades"
    )


async def test_execute_accepts_corrected_submit_in_same_session() -> None:
    notifications = [
        _tool_call_request("submit", {"outputs": {}}, 10),
        _tool_call_request(
            "submit",
            {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "b1"}]}}},
            11,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)
    calls: list[dict[str, Any]] = []

    async def submit(args: dict[str, Any]) -> None:
        calls.append(args)
        if not args["outputs"]:
            raise ValueError(
                "submit callback rejected: node discovery-1 submit missing required "
                "output port semantic_artifact; expected SemanticArtifact plan@1"
            )

    result = await agent.execute(
        context=_ctx(node_kind="worker"),
        on_checklist_update=_noop_checklist,
        on_submit=submit,
    )

    assert result.success is True
    assert calls == [
        {"outputs": {}},
        {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "b1"}]}}},
    ]
    responses = {
        sent["id"]: sent["result"] for sent in transport.sent if sent.get("id") in {10, 11}
    }
    assert responses[10]["success"] is False
    assert (
        "missing required output port semantic_artifact" in responses[10]["contentItems"][0]["text"]
    )
    assert responses[11]["success"] is True


def test_decision_prompt_explicitly_repairs_rejected_submissions_in_same_execution() -> None:
    agent, _ = _make_agent([])
    context = _ctx()
    context.submission_contract = _decision_submission_contract()
    prompt = agent._build_prompt(context, False)
    assert "Call **submit** once" not in prompt
    assert "rejected" in prompt
    assert "same execution" in prompt
    assert "accepted" in prompt
    assert "stop" in prompt


async def test_rejected_decision_then_turn_completion_returns_failure_without_another_start() -> (
    None
):
    agent, transport = _make_agent(
        [_tool_call_request("submit", {"outputs": {}}, 10), _turn_completed()]
    )
    context = _ctx()
    context.submission_contract = _decision_submission_contract()

    async def reject_submit(_invocation: SubmissionInvocation) -> None:
        raise SubmissionRejectedError(
            SubmissionAcknowledgement(
                disposition="rejected",
                message="paths_to_inspect must use supplied paths",
                rejection_category="submission_format_rejected",
                rejection_evidence=SubmissionRejectionEvidence(
                    category="submission_format_rejected",
                    final_diagnostic="paths_to_inspect must use supplied paths",
                ),
            )
        )

    result = await agent.execute(
        context=context, on_checklist_update=_noop_checklist, on_submit=reject_submit
    )
    assert result.success is False
    assert result.error is not None and "paths_to_inspect" in result.error
    assert sum(message.get("method") == "turn/start" for message in transport.sent) == 1


async def test_execute_stops_after_three_rejected_submissions() -> None:
    notifications = [
        _tool_call_request("submit", {"outputs": {"attempt": attempt}}, 10 + attempt)
        for attempt in range(3)
    ]
    agent, transport = _make_agent(notifications)

    async def reject_submit(args: dict[str, Any]) -> None:
        detail = f"invalid payload {args['outputs']['attempt']}"
        raise SubmissionRejectedError(
            SubmissionAcknowledgement(
                disposition="rejected",
                message=detail,
                rejection_category="submission_format_rejected",
                rejection_evidence=SubmissionRejectionEvidence(
                    category="submission_format_rejected",
                    final_diagnostic=detail,
                ),
            )
        )

    with pytest.raises(SubmissionRepairExhaustedError) as raised:
        await agent.execute(
            context=_ctx(node_kind="worker"),
            on_checklist_update=_noop_checklist,
            on_submit=reject_submit,
        )

    assert "first_cause=submit callback rejected:" in str(raised.value)
    assert "invalid payload 0" in str(raised.value)
    assert "last_cause=submit callback rejected:" in str(raised.value)
    assert "invalid payload 2" in str(raised.value)
    assert raised.value.attempt_limit == 3
    assert "exhausted after 3 attempts" in str(raised.value)
    assert "operator_action=" in str(raised.value)
    responses = [sent for sent in transport.sent if sent.get("id") in {10, 11, 12}]
    assert [response["result"]["success"] for response in responses] == [False, False, False]


async def test_execute_stops_after_two_rejected_decision_submissions() -> None:
    notifications = [
        _tool_call_request(
            "submit",
            {"outputs": {"decision": {"disposition": "proceed", "implementation_notes": "bad"}}},
            10,
        ),
        _tool_call_request(
            "submit",
            {"outputs": {"decision": {"disposition": "proceed", "implementation_notes": "bad"}}},
            11,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)
    context = _ctx()
    context.submission_contract = _decision_submission_contract()

    async def reject_submit(_invocation: object) -> None:
        raise SubmissionRejectedError(
            SubmissionAcknowledgement(
                disposition="rejected",
                message="invalid decision answer",
                rejection_category="submission_format_rejected",
                rejection_evidence=SubmissionRejectionEvidence(
                    category="submission_format_rejected",
                    final_diagnostic="invalid decision answer",
                ),
            )
        )

    with pytest.raises(SubmissionRepairExhaustedError) as raised:
        await agent.execute(
            context=context,
            on_checklist_update=_noop_checklist,
            on_submit=reject_submit,
        )

    assert raised.value.attempt_limit == 2
    assert "exhausted after 2 attempts" in str(raised.value)
    responses = [sent for sent in transport.sent if sent.get("id") in {10, 11}]
    assert [response["result"]["success"] for response in responses] == [False, False]


async def test_legacy_submit_rejection_does_not_terminate_before_corrected_dynamic_call() -> None:
    notifications = [
        _tool_call_started_notification("submit", {"outputs": {}}),
        _tool_call_request(
            "submit",
            {"outputs": {"semantic_artifact": {"batches": [{"batch_id": "b1"}]}}},
            12,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)
    calls: list[dict[str, Any]] = []

    async def submit(args: dict[str, Any]) -> None:
        calls.append(args)
        if not args["outputs"]:
            raise ValueError(
                "submit callback rejected: node discovery-1 submit missing required "
                "output port semantic_artifact; expected schema=SemanticArtifact, "
                "semantic identity=plan@1"
            )

    result = await agent.execute(
        context=_ctx(node_kind="worker"),
        on_checklist_update=_noop_checklist,
        on_submit=submit,
    )

    assert result.success is True
    assert len(calls) == 2
    response = next(sent for sent in transport.sent if sent.get("id") == 12)
    assert response["result"]["success"] is True


async def test_execute_silently_drops_disallowed_tool_call_events() -> None:
    """Disallowed item/tool/call events respond with failure; execution continues."""
    notifications = [
        _tool_call_request("bash", {"command": "echo hi"}, 10),
        _tool_call_request("submit", {}, 11),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    submitted: list[bool] = []

    async def capture_submit() -> None:
        submitted.append(True)

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=capture_submit,
    )

    assert submitted == [True]


async def test_execute_submit_commit_failure_feeds_back_and_continues() -> None:
    """A submit whose commit gate fails is rejected with feedback, not crashed.

    Regression: a WorktreeCommitError raised by on_submit (the pre-submit
    ruff/pyright/pytest commit gate) used to bubble up through the generic
    exception handler and kill the codex session (AgentExecutionError →
    run paused as agent_execution_error). The builder-fixable rejection must
    instead be returned to the agent as a failed tool result carrying the hook
    output, so it can fix and resubmit within the same session — mirroring the
    HTTP /submit endpoint's 409 reject-with-feedback.
    """
    notifications = [
        _tool_call_request("submit", {}, 11),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)
    submit_calls: list[bool] = []

    async def failing_submit() -> None:
        submit_calls.append(True)
        raise WorktreeCommitError(
            "/tmp/worktree",
            "pyright..............Failed\n  graph.py:154 error: ...",
        )

    # Must NOT raise — the session continues past the rejected submit.
    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=failing_submit,
    )

    assert submit_calls == [True]
    assert isinstance(result, ExecutionResult)
    # A failure tool-call response for the submit request (id=11) was sent back
    # to the agent, carrying the actionable hook output as feedback.
    submit_responses = [m for m in transport.sent if m.get("id") == 11 and "result" in m]
    assert submit_responses, "No tool-call response was sent for the submit request"
    resp = submit_responses[-1]
    assert resp["result"]["success"] is False
    text = resp["result"]["contentItems"][0]["text"]
    assert "Submission rejected" in text
    assert "pyright" in text


async def test_execute_tool_call_event_fires_matching_callback() -> None:
    """A tool-call server request from the fake transport causes the matching callback to fire."""
    notifications = [
        _tool_call_request(
            "update_checklist",
            {"req_id": "R-02", "status": "blocked", "note": "needs clarification"},
        ),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    received: list[tuple[str, ChecklistStatus, str | None]] = []

    async def capture(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        received.append((req_id, status, note))

    await agent.execute(
        context=_ctx(),
        on_checklist_update=capture,
        on_submit=_noop_submit,
    )

    assert len(received) == 1
    assert received[0] == ("R-02", ChecklistStatus.BLOCKED, "needs clarification")


async def test_execute_multiple_tool_call_events_fire_in_order() -> None:
    """Multiple tool-call server requests fire callbacks in arrival order."""
    notifications = [
        _tool_call_request("update_checklist", {"req_id": "R-01", "status": "done"}, 10),
        _tool_call_request("update_checklist", {"req_id": "R-02", "status": "done"}, 11),
        _tool_call_request("submit", {}, 12),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    checklist_calls: list[str] = []
    submitted: list[bool] = []

    async def capture_checklist(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        checklist_calls.append(req_id)

    async def capture_submit() -> None:
        submitted.append(True)

    await agent.execute(
        context=_ctx(),
        on_checklist_update=capture_checklist,
        on_submit=capture_submit,
    )

    assert checklist_calls == ["R-01", "R-02"]
    assert submitted == [True]


# ---------------------------------------------------------------------------
# 3. Output lines from agent message delta events
# ---------------------------------------------------------------------------


async def test_execute_output_event_populates_output_lines() -> None:
    """item/agentMessage/delta notifications populate ExecutionResult.output_lines."""
    notifications = [
        _agent_message_delta("Step 1 complete\n", "m1"),
        _agent_message_delta("Step 2 complete\n", "m2"),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert "Step 1 complete" in result.output_lines
    assert "Step 2 complete" in result.output_lines


async def test_execute_output_event_invokes_on_output_callback() -> None:
    """item/agentMessage/delta also calls on_output with the text."""
    notifications = [
        _agent_message_delta("Hello from agent"),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    output_received: list[list[str]] = []

    async def capture_output(lines: list[str]) -> None:
        output_received.append(lines)

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
        on_output=capture_output,
    )

    assert ["Hello from agent"] in output_received


async def test_execute_returns_execution_result_with_output_lines() -> None:
    """execute() returns ExecutionResult with output_lines from agent message deltas."""
    notifications = [
        _agent_message_delta("line one\n"),
        _agent_message_delta("line two\n"),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert isinstance(result, ExecutionResult)
    assert result.success is True
    assert result.output_lines == ["line one", "line two"]


async def test_execute_returns_execution_result_with_empty_output_when_no_output_events() -> None:
    """ExecutionResult.output_lines is empty when there are no agent message deltas."""
    notifications = [
        _tool_call_request("submit", {}),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert isinstance(result, ExecutionResult)
    assert result.success is True
    assert result.output_lines == []


async def test_execute_breaks_loop_on_turn_completed() -> None:
    """execute() stops processing after turn/completed; subsequent notifications are ignored."""
    notifications = [
        _agent_message_delta("before terminal"),
        _turn_completed(),
        # These must not appear:
        _agent_message_delta("after terminal — must not appear"),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert "before terminal" in result.output_lines
    assert "after terminal — must not appear" not in result.output_lines


async def test_decision_completion_requires_observed_owned_interrupt_terminal() -> None:
    notifications = [
        _tool_call_request(
            "submit",
            {"outputs": {"decision": {"disposition": "proceed", "implementation_notes": ""}}},
            41,
        ),
        _turn_completed(status="interrupted"),
    ]
    agent, transport = _make_agent(notifications)
    context = _ctx()
    context.submission_contract = _decision_submission_contract()

    async def stage_and_stop(_invocation: object) -> None:
        await agent.request_terminal_answer_completion()

    result = await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=stage_and_stop,
    )

    assert result.completion_cause == "terminal_answer_completed"
    assert any(message.get("method") == "turn/interrupt" for message in transport.sent)
    interrupt = next(
        message for message in transport.sent if message.get("method") == "turn/interrupt"
    )
    assert interrupt["params"] == {"threadId": "thr_test001", "turnId": "turn_test001"}


async def test_typed_close_binds_natural_terminal_and_duplicate_delivery_to_exact_turn() -> None:
    agent, transport = _make_agent(
        [
            _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
            _turn_completed(status="completed"),
        ]
    )
    context = _ctx().model_copy(update={"execution_id": "execution-close-test"})
    context.submission_contract = _decision_submission_contract()
    close_request = RunnerExecutionCloseRequest(
        execution_id="execution-close-test",
        close_request_id="close:execution-close-test:1",
        remaining_seconds=30,
    )
    deliveries = []

    async def stage_and_stop(_invocation: object) -> None:
        deliveries.append(await agent.request_execution_close(close_request))
        deliveries.append(await agent.request_execution_close(close_request))

    result = await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=stage_and_stop,
    )

    assert agent.execution_close_capability == RunnerExecutionCloseCapability(
        supported=True,
        timeout_seconds=180,
        scope="owned_turn",
        observation="terminal_notification",
    )
    assert deliveries[0] == deliveries[1]
    assert result.completion_cause == "terminal_answer_completed"
    assert result.completion_close_request_id == close_request.close_request_id
    assert [message for message in transport.sent if message.get("method") == "turn/interrupt"]
    assert (
        len([message for message in transport.sent if message.get("method") == "turn/interrupt"])
        == 1
    )
    interrupt = next(
        message for message in transport.sent if message.get("method") == "turn/interrupt"
    )
    assert interrupt["params"] == {"threadId": "thr_test001", "turnId": "turn_test001"}


async def test_typed_close_protocol_rejection_cannot_become_successful_terminal() -> None:
    protocol_rejection = {
        "jsonrpc": "2.0",
        "id": 98,
        "error": {"code": -32602, "message": "missing field `turnId`"},
    }
    agent, transport = _make_agent(
        [
            _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
            protocol_rejection,
            _turn_completed(status="completed"),
        ]
    )
    context = _ctx().model_copy(update={"execution_id": "execution-close-test"})
    context.submission_contract = _decision_submission_contract()
    close_request = RunnerExecutionCloseRequest(
        execution_id="execution-close-test",
        close_request_id="close:execution-close-test:1",
        remaining_seconds=30,
    )

    async def stage_and_stop(_invocation: object) -> None:
        await agent.request_execution_close(close_request)

    with pytest.raises(AgentExecutionError, match="turn/interrupt was rejected.*missing field"):
        await agent.execute(context, _noop_checklist, stage_and_stop)

    interrupt = next(
        message for message in transport.sent if message.get("method") == "turn/interrupt"
    )
    assert interrupt["params"] == {"threadId": "thr_test001", "turnId": "turn_test001"}


async def test_typed_close_serializes_concurrent_duplicate_delivery() -> None:
    agent, transport = _make_agent(
        [
            _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
            _turn_completed(status="completed"),
        ],
        transport_class=_GatedCloseTransport,
    )
    context = _ctx().model_copy(update={"execution_id": "execution-close-test"})
    context.submission_contract = _decision_submission_contract()
    close_request = RunnerExecutionCloseRequest(
        execution_id="execution-close-test",
        close_request_id="close:execution-close-test:1",
        remaining_seconds=30,
    )
    deliveries = []

    async def stage_and_stop(_invocation: object) -> None:
        first = asyncio.create_task(agent.request_execution_close(close_request))
        second = asyncio.create_task(agent.request_execution_close(close_request))
        await transport.close_write_started.wait()
        transport.release_close_write.set()
        deliveries.extend(await asyncio.gather(first, second))

    result = await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=stage_and_stop,
    )

    assert deliveries[0] == deliveries[1]
    assert transport.close_writes == 1
    assert result.completion_close_request_id == close_request.close_request_id


async def test_typed_close_lost_ack_is_not_retried_as_a_new_effect() -> None:
    agent, transport = _make_agent(
        [
            _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
            _turn_completed(status="completed"),
        ],
        transport_class=_LostCloseAckTransport,
    )
    context = _ctx().model_copy(update={"execution_id": "execution-close-test"})
    context.submission_contract = _decision_submission_contract()
    close_request = RunnerExecutionCloseRequest(
        execution_id="execution-close-test",
        close_request_id="close:execution-close-test:1",
        remaining_seconds=30,
    )

    async def stage_and_stop(_invocation: object) -> None:
        with pytest.raises(OSError, match="acknowledgement was lost"):
            await agent.request_execution_close(close_request)
        with pytest.raises(ValueError, match="no delivery evidence"):
            await agent.request_execution_close(close_request)
        with pytest.raises(ValueError, match="different close request"):
            await agent.request_execution_close(
                close_request.model_copy(update={"close_request_id": "close:other"})
            )

    result = await agent.execute(
        context=context,
        on_checklist_update=_noop_checklist,
        on_submit=stage_and_stop,
    )

    assert transport.close_writes == 1
    assert result.completion_close_request_id == close_request.close_request_id


async def test_typed_close_does_not_accept_unrelated_terminal_turn() -> None:
    unrelated_terminal = _turn_completed(status="completed")
    unrelated_terminal["params"]["turn"]["id"] = "another-turn"
    agent, _transport = _make_agent(
        [
            _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
            unrelated_terminal,
        ]
    )
    context = _ctx().model_copy(update={"execution_id": "execution-close-test"})
    context.submission_contract = _decision_submission_contract()

    async def stage_and_stop(_invocation: object) -> None:
        await agent.request_execution_close(
            RunnerExecutionCloseRequest(
                execution_id="execution-close-test",
                close_request_id="close:execution-close-test:1",
                remaining_seconds=30,
            )
        )

    with pytest.raises(AgentExecutionError, match="terminal notification.*active turn"):
        await agent.execute(
            context=context,
            on_checklist_update=_noop_checklist,
            on_submit=stage_and_stop,
        )


async def test_decision_ack_loss_after_staging_continues_to_owned_terminal() -> None:
    request_id = 41
    transport = _AckFailingStdioTransport(
        [
            _initialize_response(),
            _thread_start_response(),
            _turn_start_response(),
            _tool_call_request(
                "submit",
                {
                    "outputs": {
                        "decision": {
                            "disposition": "proceed",
                            "implementation_notes": "",
                        }
                    }
                },
                request_id,
            ),
            _turn_completed(status="interrupted"),
        ],
        request_id,
    )
    agent = CodexServerAgent(
        api_key=None,
        local_provider="openai",
        _transport=transport,
        _environ={},
    )
    context = _ctx()
    context.submission_contract = _decision_submission_contract()
    submissions: list[object] = []

    async def stage_and_stop(invocation: object) -> SubmissionAcknowledgement:
        submissions.append(invocation)
        await agent.request_terminal_answer_completion()
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="staged",
            execution_id=context.task_id,
        )

    result = await agent.execute(context, _noop_checklist, stage_and_stop)

    assert len(submissions) == 1
    assert len(transport.failed_responses) == 1
    assert not any(
        message.get("id") == request_id and "result" in message for message in transport.sent
    )
    assert result.success
    assert result.completion_cause == "terminal_answer_completed"


async def test_clarification_completion_uses_owned_interrupt_terminal() -> None:
    notifications = [
        _tool_call_request(
            "request_clarification",
            {"question": "Which audience should see this?"},
            41,
        ),
        _turn_completed(status="interrupted"),
    ]
    agent, transport = _make_agent(notifications)
    context = _ctx()
    context.available_tools = ["request_clarification", "submit"]
    questions: list[str] = []

    async def clarify_and_stop(question: str) -> str:
        questions.append(question)
        await agent.request_terminal_answer_completion()
        return '{"status":"awaiting_user_input"}'

    context.clarification_callback = clarify_and_stop
    result = await agent.execute(context, _noop_checklist, _noop_submit)

    assert questions == ["Which audience should see this?"]
    assert result.success
    assert result.completion_cause == "terminal_answer_completed"
    assert any(message.get("method") == "turn/interrupt" for message in transport.sent)


async def test_recovery_execution_exposes_and_routes_complete_recovery() -> None:
    notifications = [
        _tool_call_request(
            "complete_recovery",
            {"outcome": "retry", "notes": "repair applied"},
            41,
        ),
        _turn_completed(),
    ]
    agent, transport = _make_agent(notifications)
    calls: list[tuple[str, str | None]] = []

    async def complete(outcome: str, notes: str | None) -> None:
        calls.append((outcome, notes))

    result = await agent.execute(
        _ctx(),
        _noop_checklist,
        _noop_submit,
        on_complete_recovery=complete,
    )

    assert result.success
    assert calls == [("retry", "repair applied")]
    thread_start = next(
        message for message in transport.sent if message.get("method") == "thread/start"
    )
    names = {tool["name"] for tool in thread_start["params"]["dynamicTools"]}
    assert names == {"complete_recovery"}


async def test_decision_refuses_dynamic_tool_after_staging_and_still_completes() -> None:
    notifications = [
        _tool_call_request(
            "submit",
            {
                "outputs": {
                    "decision": {
                        "disposition": "proceed",
                        "implementation_notes": "",
                    }
                }
            },
            41,
        ),
        _tool_call_request(
            "update_checklist",
            {"req_id": "R-01", "status": "done"},
            42,
        ),
        _turn_completed(status="interrupted"),
    ]
    agent, transport = _make_agent(notifications)
    context = _ctx()
    context.submission_contract = _decision_submission_contract()
    checklist_calls: list[str] = []

    async def checklist(req_id: str, _status: ChecklistStatus, _note: str | None) -> None:
        checklist_calls.append(req_id)

    async def stage_and_stop(_invocation: object) -> SubmissionAcknowledgement:
        await agent.request_terminal_answer_completion()
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="staged",
            execution_id=context.task_id,
        )

    result = await agent.execute(context, checklist, stage_and_stop)

    assert checklist_calls == []
    refused = next(message for message in transport.sent if message.get("id") == 42)
    assert refused["result"]["success"] is False
    assert "refused after terminal answer staging" in refused["result"]["contentItems"][0]["text"]
    assert result.success
    assert result.completion_cause == "terminal_answer_completed"


async def test_decision_catalog_exposes_only_submit_callback_by_default() -> None:
    context = _ctx(node_kind="planner", node_role="planner")
    context.submission_contract = _decision_submission_contract()
    context.required_tools = RELIABLE_PLAN_REQUIRED_TOOL_NAMES
    context.available_tools = ["update_checklist", "request_clarification", "submit_graph_patch"]
    agent, transport = _make_agent([_turn_completed()])

    await agent.execute(context, _noop_checklist, _noop_submit)

    thread_start = next(
        message for message in transport.sent if message.get("method") == "thread/start"
    )
    assert [spec["name"] for spec in thread_start["params"]["dynamicTools"]] == ["submit"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"outputs": {"decision": {"disposition": "proceed"}}},
        {"outputs": {"decision": {"disposition": "invented"}}},
        {
            "outputs": {
                "decision": {
                    "disposition": "proceed",
                    "implementation_notes": "",
                    "unexpected": True,
                }
            }
        },
        {"outputs": {"unknown": {"disposition": "proceed"}}},
        {
            "outputs": {
                "decision": {
                    "disposition": "proceed",
                    "implementation_notes": "",
                }
            },
            "unexpected": True,
        },
    ],
)
async def test_decision_codex_ingress_routes_complete_invalid_arguments_to_callback(
    arguments: dict[str, Any],
) -> None:
    agent, transport = _make_agent([_tool_call_request("submit", arguments, 41), _turn_completed()])
    context = _ctx(node_kind="planner", node_role="planner")
    context.submission_contract = _decision_submission_contract()
    calls: list[object] = []

    async def on_submit(invocation: object) -> SubmissionAcknowledgement:
        calls.append(invocation)
        raise ValueError("authoritative decision ingress rejected the answer")

    await agent.execute(context, _noop_checklist, on_submit)

    response = next(message for message in transport.sent if message.get("id") == 41)
    assert response["result"]["success"] is False
    assert len(calls) == 1
    invocation = calls[0]
    assert isinstance(invocation, SubmissionInvocation)
    assert invocation.arguments == arguments


async def test_requested_without_sent_interrupt_does_not_claim_terminal_completion() -> None:
    agent, _transport = _make_agent([_turn_completed()])
    agent._terminal_answer_requested = True  # pyright: ignore[reportPrivateUsage]

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.completion_cause is None


async def test_execute_mixed_events_produces_correct_output_and_callbacks() -> None:
    """Mixed tool-call and output notifications are all processed correctly."""
    notifications = [
        _agent_message_delta("starting work\n"),
        _tool_call_request("update_checklist", {"req_id": "R-01", "status": "done"}, 10),
        _agent_message_delta("work complete\n"),
        _tool_call_request("submit", {}, 11),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    checklist_calls: list[str] = []
    submitted: list[bool] = []

    async def capture_checklist(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        checklist_calls.append(req_id)

    async def capture_submit() -> None:
        submitted.append(True)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=capture_checklist,
        on_submit=capture_submit,
    )

    assert result.output_lines == ["starting work", "work complete"]
    assert checklist_calls == ["R-01"]
    assert submitted == [True]


# ---------------------------------------------------------------------------
# 4. Handshake messages
# ---------------------------------------------------------------------------


async def test_execute_posts_to_sessions_endpoint() -> None:
    """execute() sends a thread/start message with a non-empty userMessage in turn/start."""
    agent, transport = _make_agent([_turn_completed()])

    await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    # thread/start must be sent with cwd and approvalPolicy
    thread_starts = [m for m in transport.sent if m.get("method") == "thread/start"]
    assert thread_starts, "No thread/start message was sent"
    params = thread_starts[0].get("params", {})
    assert params.get("approvalPolicy") == "never"
    assert params.get("cwd") == "/tmp/transport-test"


async def test_execute_passes_worktree_cwd_to_stdio_mcp_server() -> None:
    """Command MCP servers with cwd='worktree' start from the task worktree."""
    agent, transport = _make_agent([_turn_completed()])
    mcp = MCPServerConfig(
        name="codesight",
        command="npx",
        args=["-y", "codesight", "--mcp"],
        cwd="worktree",
    )

    await agent.execute(
        context=_ctx(mcp_servers=[mcp]),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    thread_starts = [m for m in transport.sent if m.get("method") == "thread/start"]
    params = thread_starts[0].get("params", {})
    assert "mcpServers" not in params
    assert params["config"]["mcp_servers"] == {
        "codesight": {
            "command": "npx",
            "args": ["-y", "codesight", "--mcp"],
            "cwd": "/tmp/transport-test",
            "tool_timeout_sec": 30,
        }
    }


async def test_execute_routes_update_checklist_tool_call() -> None:
    """Fake transport returns an update_checklist item/tool/call; on_checklist_update is invoked."""
    notifications = [
        _tool_call_request(
            "update_checklist", {"req_id": "R-01", "status": "done", "note": "requirement met"}
        ),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)
    received: list[tuple[str, ChecklistStatus, str | None]] = []

    async def capture(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        received.append((req_id, status, note))

    await agent.execute(
        context=_ctx(),
        on_checklist_update=capture,
        on_submit=_noop_submit,
    )

    assert len(received) == 1
    req_id, status, note = received[0]
    assert req_id == "R-01"
    assert status == ChecklistStatus.DONE
    assert note is not None


# ---------------------------------------------------------------------------
# 5. Error paths
# ---------------------------------------------------------------------------


async def test_execute_raises_agent_not_available_on_transport_failure() -> None:
    """When the transport raises OSError on send, execute() raises AgentNotAvailableError."""
    transport = _FailingStdioTransport()
    agent = CodexServerAgent(api_key=None, _transport=transport, _environ={})

    with pytest.raises(AgentNotAvailableError):
        await agent.execute(
            context=_ctx(),
            on_checklist_update=_noop_checklist,
            on_submit=_noop_submit,
        )


# ---------------------------------------------------------------------------
# 6. Token usage extraction from turn/completed
# ---------------------------------------------------------------------------


async def test_execute_extracts_usage_from_turn_completed() -> None:
    """Token usage in turn/completed is reflected in ExecutionResult.metrics."""
    notifications = [
        _turn_completed(
            usage={
                "input_tokens": 5000,
                "output_tokens": 1200,
                "cache_read_tokens": 300,
            }
        ),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.metrics.gen_ai_usage_input_tokens == 5000
    assert result.metrics.gen_ai_usage_output_tokens == 1200
    assert result.metrics.gen_ai_usage_cache_read_input_tokens == 300


async def test_execute_zero_usage_when_no_usage_field() -> None:
    """When turn/completed has no usage, metrics default to zero."""
    notifications = [_turn_completed()]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.metrics.gen_ai_usage_input_tokens == 0
    assert result.metrics.gen_ai_usage_output_tokens == 0
    assert result.metrics.gen_ai_usage_cache_read_input_tokens == 0


# ---------------------------------------------------------------------------
# 7. Action counting
# ---------------------------------------------------------------------------


async def test_execute_counts_tool_call_dispatches() -> None:
    """item/tool/call dispatches increment num_actions in metrics."""
    notifications = [
        _tool_call_request("update_checklist", {"req_id": "R-01", "status": "done"}, 10),
        _tool_call_request("submit", {}, 11),
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.metrics.num_actions >= 2


async def test_execute_counts_item_completed_as_actions() -> None:
    """item/completed notifications (non-agentMessage) are counted as actions."""
    notifications = [
        _item_completed("shellCommand", "item_001"),
        _item_completed("fileEdit", "item_002"),
        _item_completed("agentMessage", "item_003"),  # Should NOT count
        _turn_completed(),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    # 2 non-agentMessage item/completed events
    assert result.metrics.num_actions == 2


async def test_execute_combined_metrics() -> None:
    """Full session with tool calls, items, and usage produces correct combined metrics."""
    notifications = [
        _agent_message_delta("working on it\n"),
        _item_completed("shellCommand", "item_001"),
        _tool_call_request("update_checklist", {"req_id": "R-01", "status": "done"}, 10),
        _item_completed("fileEdit", "item_002"),
        _tool_call_request("submit", {}, 11),
        _turn_completed(
            usage={
                "input_tokens": 10000,
                "output_tokens": 2500,
                "cache_read_tokens": 1000,
            }
        ),
    ]
    agent, _ = _make_agent(notifications)
    checklist_calls: list[str] = []
    submitted: list[bool] = []

    async def capture_checklist(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        checklist_calls.append(req_id)

    async def capture_submit() -> None:
        submitted.append(True)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=capture_checklist,
        on_submit=capture_submit,
    )

    # Verify callbacks fired
    assert checklist_calls == ["R-01"]
    assert submitted == [True]

    # Verify output
    assert "working on it" in result.output_lines

    # Verify metrics: 2 item/completed (non-agentMessage) + 2 tool/call dispatches = 4
    assert result.metrics.num_actions == 4
    assert result.metrics.gen_ai_usage_input_tokens == 10000
    assert result.metrics.gen_ai_usage_output_tokens == 2500
    assert result.metrics.gen_ai_usage_cache_read_input_tokens == 1000
    assert result.metrics.duration_ms >= 0


async def test_real_stdio_transport_reads_large_ndjson_lines_without_limit_overrun() -> None:
    """recv() reads large JSON-RPC messages split into small stdout chunks."""
    payload = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"text": "x" * (2 * 1024 * 1024)},
            }
        ).encode()
        + b"\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode()
        + b"\n"
    )
    transport = RealStdioTransport(cast(Any, _ChunkedFakeProcess(payload=payload, chunk_size=1024)))

    first = await transport.recv()
    second = await transport.recv()

    assert first["id"] == 1
    assert second["method"] == "ping"


async def test_real_stdio_transport_discards_oversized_lines_and_recovers() -> None:
    """recv() drops oversized non-delimited lines and continues with following frames."""
    payload = (
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"text": "x" * (17 * 1024 * 1024)}}
        ).encode()
        + b"\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}).encode()
        + b"\n"
    )
    transport = RealStdioTransport(
        cast(Any, _ChunkedFakeProcess(payload=payload, chunk_size=64 * 1024))
    )

    second = await transport.recv()

    assert second["id"] == 2
    assert second["result"]["ok"] is True


async def test_real_transport_eof_error_retains_sanitized_app_server_diagnostic() -> None:
    """EOF failures identify the server boundary without leaking CODEX_HOME secrets."""
    responses = (
        b"\n".join(
            json.dumps(message).encode()
            for message in [
                _initialize_response(),
                _thread_start_response(),
                _turn_start_response(),
            ]
        )
        + b"\n"
    )
    stderr = (
        b"app-server failed at /private/tmp/orchestrator-codex-secret/auth.json "
        b"api_key=super-secret-token\n"
    )
    transport = RealStdioTransport(cast(Any, _DiagnosticFakeProcess(responses, stderr)))
    agent = CodexServerAgent(api_key=None, _transport=transport, _environ={})

    with pytest.raises(AgentNotAvailableError) as exc_info:
        await agent.execute(
            context=_ctx(),
            on_checklist_update=_noop_checklist,
            on_submit=_noop_submit,
        )

    message = exc_info.value.reason
    assert "pid=4242" in message
    assert "exit_code=17" in message
    assert "thread_id=thr_test001" in message
    assert "last_rpc=turn/start id=3" in message
    assert "<CODEX_HOME>" in message
    assert "super-secret-token" not in message


async def test_execute_builds_structured_action_log_from_notifications() -> None:
    """execute() persists assistant text and tool activity into action_log entries."""
    notifications = [
        _agent_message_delta("Inspecting repo"),
        {
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {
                "item": {
                    "id": "cmd_1",
                    "type": "commandExecution",
                    "command": "rg -n Codex src",
                    "status": "completed",
                    "exitCode": 0,
                    "aggregatedOutput": "src/example.py:1:Codex",
                }
            },
        },
        _tool_call_request("update_checklist", {"req_id": "R-01", "status": "done"}, 10),
        _turn_completed(
            usage={
                "input_tokens": 120,
                "output_tokens": 40,
                "cache_read_tokens": 10,
            }
        ),
    ]
    agent, _ = _make_agent(notifications)

    result = await agent.execute(
        context=_ctx(),
        on_checklist_update=_noop_checklist,
        on_submit=_noop_submit,
    )

    assert result.action_log is not None
    entries = result.action_log.entries
    assert [entry.kind.value for entry in entries] == [
        "assistant_text",
        "tool_use",
        "tool_result",
        "tool_use",
        "tool_result",
        "result",
    ]
    assert entries[0].text == "Inspecting repo"
    assert entries[1].tool_use is not None
    assert entries[1].tool_use.tool_name == "bash"
    assert entries[2].tool_result is not None
    assert entries[2].tool_result.output == "src/example.py:1:Codex"
    assert entries[3].tool_use is not None
    assert entries[3].tool_use.tool_name == "update_checklist"
    assert entries[4].tool_result is not None
    assert entries[4].tool_result.success is True
    assert result.action_log.gen_ai_usage_input_tokens == 120
    assert result.action_log.gen_ai_usage_output_tokens == 40


@pytest.mark.graph_qualification
async def test_spawned_transport_owns_staged_close_and_drains_process(tmp_path: Path) -> None:
    messages = [
        _initialize_response(),
        _thread_start_response(),
        _turn_start_response(),
        _tool_call_request("submit", {"outputs": {"decision": {}}}, 41),
    ]
    script = tmp_path / "protocol.py"
    script.write_text(
        "import json, sys\n"
        + f"messages = {messages!r}\n"
        + "for message in messages: print(json.dumps(message), flush=True)\n"
        + "for line in sys.stdin:\n"
        + "    message = json.loads(line)\n"
        + "    if message.get('method') == 'turn/interrupt':\n"
        + f"        print(json.dumps({_turn_completed(status='interrupted')!r}), flush=True)\n"
    )
    owned_home = tmp_path / "home"
    owned_home.mkdir()
    processes: list[asyncio.subprocess.Process] = []

    class ProcessAgent(CodexServerAgent):
        async def _spawn_transport(
            self,
            context: ExecutionContext,
            on_agent_metadata: Any,
        ) -> tuple[RealStdioTransport, bool, Path]:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            processes.append(process)
            return RealStdioTransport(process), True, owned_home

    agent = ProcessAgent(api_key=None, _environ={})
    context = _ctx().model_copy(update={"execution_id": "execution-spawn-close"})
    context.submission_contract = _decision_submission_contract()
    request = RunnerExecutionCloseRequest(
        execution_id="execution-spawn-close",
        close_request_id="close:spawn:1",
        remaining_seconds=30,
    )
    deliveries = []

    async def submit(_invocation: object) -> None:
        deliveries.append(await agent.request_execution_close(request))

    result = await asyncio.wait_for(
        agent.execute(
            context=context,
            on_checklist_update=_noop_checklist,
            on_submit=submit,
        ),
        timeout=2,
    )
    assert len(deliveries) == 1
    assert deliveries[0].transport_session_id == "thr_test001:turn_test001"
    assert result.completion_cause == "terminal_answer_completed"
    assert result.completion_close_request_id == request.close_request_id
    assert processes[0].returncode is not None
    assert not owned_home.exists()
