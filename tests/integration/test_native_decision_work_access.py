"""The consumed native wrapper distinguishes repository work from judgment."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import build_projection, node_payload_view
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.runners import CodexServerAgent, ExecutionContext, SubmissionInvocation
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.unit.test_graph_decisions import _work_result_projection, decision_successor_events
from tests.unit.test_implementation_plan_worker_prompt import _governed_context
from tests.unit.test_rejected_plan_correction_decision import _rejected_amendment_events


pytestmark = pytest.mark.graph_qualification


def _context(kind: str, path: Path) -> GraphDispatchContext:
    if kind == "initial_worker":
        return replace(_governed_context(), worktree_path=str(path))
    if kind == "effectful_worker":
        projection, node_id = _work_result_projection(), "worker-core"
    elif kind == "batch_planner":
        projection, node_id = build_projection(decision_successor_events()), "planner-plan"
    else:
        events, node_id, _ = _rejected_amendment_events()
        projection = build_projection(events)
    node = node_payload_view(projection, node_id)
    assert node is not None
    return GraphDispatchContext(
        run_id="native-work",
        node_id=node_id,
        node_kind=node["kind"],
        node_role=node["role"],
        node_payload=dict(node),
        requirements=[],
        worktree_path=str(path),
        lease_id="lease",
        lease_generation=1,
        execution_id="execution",
        base_snapshot_id="base",
        dispatch_event_id="dispatch",
        graph_projection=projection,
    )


async def _assert_native_access(tmp_path: Path, kind: str) -> None:
    (tmp_path / "PROTOCOL_REVISION.md").write_text("Read-only authoritative protocol input.\n")
    context = _context(kind, tmp_path)
    transport = ScriptedJsonRpcTransport(
        _handshake_and(
            _tool_call(
                10,
                "submit",
                {"outputs": {"decision": {"status": "ready", "summary": "native input probe"}}},
            ),
            _turn_completed(),
        )
    )
    runner = CodexServerAgent(api_key=None, _transport=transport, _environ={})

    async def checklist(*_args: Any) -> None:
        return None

    async def submit(_invocation: SubmissionInvocation) -> None:
        return None

    await runner.execute(
        context=ExecutionContext(
            run_id=context.run_id,
            execution_id=context.execution_id,
            task_id=context.node_id,
            working_dir=str(tmp_path),
            prompt=render_graph_node_prompt(context),
            requirements=[],
            node_kind=context.node_kind,
            node_role=context.node_role,
            submission_contract=_submission_contract(context),
        ),
        on_checklist_update=checklist,
        on_submit=submit,
    )
    turn = next(message for message in transport.sent if message.get("method") == "turn/start")
    prompt = "\n".join(item["text"] for item in turn["params"]["input"] if item["type"] == "text")
    assert (
        Path(turn["params"]["cwd"], "PROTOCOL_REVISION.md").read_text()
        == "Read-only authoritative protocol input.\n"
    )
    assert "using only the bounded evidence and choices" not in prompt
    if context.node_kind == "worker":
        assert "Perform the declared work in the repository" in prompt
        assert "access mode, scope, and prohibited actions" in prompt
    else:
        assert "read-only repository inspection" in prompt
        assert "Do not modify files" in prompt
        assert "supplied choices and aliases" in prompt


async def test_native_initial_plan_worker_can_perform_read_only_discovery(tmp_path: Path) -> None:
    await _assert_native_access(tmp_path, "initial_worker")


async def test_native_effectful_worker_can_perform_authorized_repository_work(
    tmp_path: Path,
) -> None:
    await _assert_native_access(tmp_path, "effectful_worker")


async def test_native_batch_planner_can_read_protocol_without_write_authority(
    tmp_path: Path,
) -> None:
    await _assert_native_access(tmp_path, "batch_planner")


async def test_native_correction_planner_can_inspect_scope_without_broadening_choices(
    tmp_path: Path,
) -> None:
    await _assert_native_access(tmp_path, "correction_planner")
