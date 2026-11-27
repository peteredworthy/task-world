"""Native plan-worker transport consumes the enforced executable declaration policy."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import ImplementationPlanCompilation, compile_implementation_plan
from orchestrator.graph_runtime import render_graph_node_prompt
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.runners import (
    CodexServerAgent,
    ExecutionContext,
    SubmissionAcknowledgement,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmissionRejectionEvidence,
)
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.unit.test_implementation_plan_worker_prompt import (
    _governed_context,
    _incident,
    _work_contract,
)


pytestmark = pytest.mark.graph_qualification


async def test_native_worker_receives_required_map_and_repairs_wrong_binding_in_same_execution(
    tmp_path: Path,
) -> None:
    context = _governed_context()
    assert context.node_kind == "worker"
    contract = _submission_contract(context)
    assert contract is not None
    wrong = deepcopy(_incident()["accepted_plan"])
    required = _incident()["required_batch_commands"]
    corrected = deepcopy(wrong)
    corrected["batches"][0]["checks"].append(
        {"name": "exact governed invocation", "command_definition": {"cmd": required["single"]}}
    )
    transport = ScriptedJsonRpcTransport(
        _handshake_and(
            _tool_call(10, "submit", {"outputs": {"semantic_artifact": wrong}}),
            _tool_call(11, "submit", {"outputs": {"semantic_artifact": corrected}}),
            _turn_completed(),
        )
    )
    runner = CodexServerAgent(api_key=None, _transport=transport, _environ={})
    accepted: list[ImplementationPlanCompilation] = []
    invocations: list[SubmissionInvocation] = []
    starts: list[None] = []

    async def admit_start() -> None:
        starts.append(None)
        assert len(starts) == 1

    async def checklist(*_args: Any) -> None:
        return None

    async def submit(invocation: SubmissionInvocation) -> None:
        invocations.append(invocation)
        try:
            compiled = compile_implementation_plan(
                context.graph_projection,
                node_id=context.node_id,
                execution_id=context.execution_id,
                answer=invocation.arguments["outputs"]["semantic_artifact"],
            )
        except ValueError as error:
            raise SubmissionRejectedError(
                SubmissionAcknowledgement(
                    disposition="rejected",
                    message=str(error),
                    execution_id=invocation.execution_id,
                    rejection_category="submission_format_rejected",
                    rejection_evidence=SubmissionRejectionEvidence(
                        category="submission_format_rejected", final_diagnostic=str(error)
                    ),
                )
            ) from error
        accepted.append(compiled)

    result = await runner.execute(
        context=ExecutionContext(
            run_id=context.run_id,
            task_id=context.node_id,
            execution_id=context.execution_id,
            working_dir=str(tmp_path),
            prompt=render_graph_node_prompt(context),
            requirements=[],
            node_kind="worker",
            node_role="discovery",
            submission_contract=contract,
            before_model_start=admit_start,
        ),
        on_checklist_update=checklist,
        on_submit=submit,
    )
    assert result.success is True
    assert len(starts) == 1
    assert len(invocations) == 2
    assert len(accepted) == 1
    assert {invocation.execution_id for invocation in invocations} == {context.execution_id}
    assert len({invocation.transport_session_id for invocation in invocations}) == 1
    turns = [message for message in transport.sent if message.get("method") == "turn/start"]
    assert len(turns) == 1
    sent_prompt = "\n".join(
        item["text"] for item in turns[0]["params"]["input"] if item.get("type") == "text"
    )
    consumed_contract = _work_contract(sent_prompt)
    policy = consumed_contract["check_policy"]
    assert policy["required_batch_commands"] == required
    assert (
        policy["binding_invocations"]["dynamic_feature_hidden_oracle"]["invocation"]
        == _incident()["hidden_oracle_command"]
    )
    assert required["single"] != _incident()["hidden_oracle_command"]
    assert "checks" in policy["execution_declaration_rule"]
    assert "prose" in policy["execution_declaration_rule"]
    rejected = next(message["result"] for message in transport.sent if message.get("id") == 10)
    assert rejected["success"] is False
    assert "exact required executable check" in str(rejected)
    compiled_checks = accepted[0].semantic_record.value.content["batches"][0]["checks"]
    assert compiled_checks[-1]["command_definition"] == {"cmd": required["single"]}
    assert not any(op.get("node", {}).get("access_mode") == "write" for op in accepted[0].ops)
