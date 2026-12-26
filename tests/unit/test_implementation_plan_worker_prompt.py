"""The consumed plan-worker route must retain the exact executable check policy."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import build_projection, resolve_implementation_plan_context
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime.prompts import MAX_GRAPH_PROMPT_CHARS
from tests.unit.test_initial_planning_decision import _discovery_context


pytestmark = pytest.mark.graph_qualification


def _incident() -> dict[str, Any]:
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/graph/correction_scope_2f128f26.json").read_text()
    )


def _governed_context() -> GraphDispatchContext:
    incident = _incident()
    return _discovery_context(
        extra_run_config={
            "evaluation_batch_commands": incident["required_batch_commands"],
            "hidden_oracle_command": incident["hidden_oracle_command"],
        }
    )


def _work_contract(prompt: str) -> dict[str, Any]:
    return json.JSONDecoder().raw_decode(prompt.split("work_contract: ", maxsplit=1)[1])[0]


def test_actual_worker_prompt_keeps_check_policy_when_optional_evidence_is_truncated() -> None:
    context = _governed_context()
    events = []
    for event in context.graph_events:
        payload = deepcopy(event.payload)
        if payload.get("record_type") == "routine_snapshot":
            payload["value"]["description"] = "irrelevant optional description " * 8_000
        events.append(event.model_copy(update={"payload": payload}))
    context = replace(
        context,
        graph_events=events,
        graph_projection=build_projection(events),
        node_payload={
            **context.node_payload,
            "title": "title " * 2_000,
            "task_context": "background " * 10_000,
        },
    )
    assert context.node_kind == "worker"
    protected = resolve_implementation_plan_context(
        context.graph_projection, context.node_id
    ).protected_question_context()
    prompt = render_graph_node_prompt(context)
    assert "user outcomes" in prompt
    assert "input/output pairs" not in prompt
    assert len(prompt) <= MAX_GRAPH_PROMPT_CHARS
    assert '"truncated": true' in prompt
    contract = _work_contract(prompt)
    policy = contract["check_policy"]
    assert policy["required_batch_commands"] == _incident()["required_batch_commands"]
    broad = policy["binding_invocations"]["dynamic_feature_hidden_oracle"]
    assert broad["invocation"] == _incident()["hidden_oracle_command"]
    assert broad["shell"] is True
    assert broad["execution_evidence"] is False
    assert "prose" in policy["execution_declaration_rule"]
    assert "different argument variant" in policy["execution_declaration_rule"]
    for key in ("discovery_objective", "discovery_obligations", "planning_stage_policy"):
        assert contract[key] == protected[key]


def test_oversized_required_worker_check_policy_refuses_instead_of_disappearing() -> None:
    context = _discovery_context(
        extra_run_config={"required_batch_commands": {"parser": "a" * 40_000}}
    )
    with pytest.raises(InvalidExecutionContractError, match="required worker contract"):
        render_graph_node_prompt(context)
