"""Behavioral coverage for decision-v1 schema consumers and tool precedence."""

from __future__ import annotations

import inspect
import json
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, ValidationError
import pytest

from orchestrator.graph import (
    BATCH_DECISION_SCHEMA_ID,
    BATCH_DECISION_SCHEMA_VERSION,
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
    batch_decision_schema,
    build_projection,
    decision_plan_declaration,
    node_payload_view,
)
from orchestrator.graph_runtime import GraphDispatchContext
from orchestrator.graph_runtime.dispatch import (
    _prompt_for_node,
    _prompt_summary_for_node,
    _submission_contract,
)
from orchestrator.graph_runtime.prompts import can_submit_graph_patch
from orchestrator.graph_runtime.prompts import _bounded_decision_json, _bounded_json
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime import graph_mcp_tools
from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server
from orchestrator.runners import (
    CLIAgent,
    ExecutionContext,
    RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    SubmissionOutputContract,
    SubmissionRejectedError,
    build_codex_server_prompt,
    build_dynamic_tool_specs,
    resolve_dispatch_tools,
    submission_prompt_instruction,
    submission_tool_input_schema,
)
from tests.unit.test_graph_decisions import _work_result_projection, decision_successor_events


_STALE_MUTATION_TOOLS = [
    "construct_reliable_plan_region",
    "submit_graph_patch",
    "create_effectful_batch",
]

_FROZEN_FEATURE_SPEC_PATH = "docs/core-feature.md"
_FROZEN_FEATURE_SPEC_CONTENT = (
    "Implement the bounded core in src/core.py. Preserve existing public behavior; "
    "declare an executable unit check and require independent verification before completion."
)


def test_graph_mcp_adapter_uses_only_public_fastmcp_and_runner_boundaries() -> None:
    source = inspect.getsource(graph_mcp_tools)

    assert "._tool_manager" not in source
    assert ".fn_metadata" not in source
    assert "from orchestrator.runners.types" not in source


def _compiled_successor_context() -> GraphDispatchContext:
    events = []
    for item in decision_successor_events():
        if (
            item.event_type == "output_record_accepted"
            and item.payload.get("record_id") == "routine-snapshot-record"
        ):
            value = dict(item.payload["value"])
            value["dynamic_feature"] = {
                **value["dynamic_feature"],
                "feature_spec_path": _FROZEN_FEATURE_SPEC_PATH,
                "feature_spec_content": _FROZEN_FEATURE_SPEC_CONTENT,
            }
            item = item.model_copy(update={"payload": {**item.payload, "value": value}})
        events.append(item)
    projection = build_projection(events)
    return GraphDispatchContext(
        run_id="run-1",
        node_id="planner-plan",
        node_kind="planner",
        node_role="planner",
        node_payload=dict(node_payload_view(projection, "planner-plan")),
        requirements=["Implement the bounded requirement."],
        worktree_path="/tmp/worktree",
        lease_id="lease-1",
        lease_generation=1,
        execution_id="execution-1",
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
        graph_projection=projection,
        graph_events=events,
    )


def _batch_decision_contract() -> SubmissionContract:
    return SubmissionContract(
        interaction_contract="decision-v1",
        outputs=(
            SubmissionOutputContract(
                port="decision",
                schema_name="BatchDecision",
                semantic_schema_id=BATCH_DECISION_SCHEMA_ID,
                semantic_schema_version=BATCH_DECISION_SCHEMA_VERSION,
                # The explicit interaction marker, not provider-local schema
                # metadata, classifies this submission.
                semantic_role="legacy-looking-role",
                content_json_schema=batch_decision_schema(),
            ),
        ),
    )


def _implementation_plan_contract() -> SubmissionContract:
    return SubmissionContract(
        interaction_contract="decision-v1",
        outputs=(
            SubmissionOutputContract(
                port="semantic_artifact",
                schema_name="ImplementationPlan",
                semantic_schema_id=DECISION_PLAN_SCHEMA_ID,
                semantic_schema_version=DECISION_PLAN_SCHEMA_VERSION,
                semantic_role="implementation_plan",
                content_json_schema=decision_plan_declaration().json_schema,
            ),
        ),
    )


def _execution_context(contract: SubmissionContract) -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        execution_id="execution-1",
        task_id="planner-plan",
        working_dir="/tmp/worktree",
        prompt="Use the supplied question and bounded evidence.",
        requirements=["Assess the selected batch."],
        node_kind="planner",
        node_role="planner",
        graph_mcp_url="http://localhost:8000/mcp-graph/token/sse",
        available_tools=list(_STALE_MUTATION_TOOLS),
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
        submission_contract=contract,
    )


def test_submission_contract_marker_defaults_legacy_and_rejects_unknown_values() -> None:
    assert SubmissionContract().interaction_contract == "legacy"
    with pytest.raises(ValidationError, match="interaction_contract"):
        SubmissionContract.model_validate({"interaction_contract": "decision-v2"})


def test_provider_metadata_cannot_select_decision_mode() -> None:
    legacy = SubmissionContract(
        outputs=(
            SubmissionOutputContract(
                port="decision",
                schema_name="BatchDecision",
                semantic_role="batch_decision",
                content_json_schema=batch_decision_schema(),
            ),
        )
    )
    names = [spec["name"] for spec in build_dynamic_tool_specs(context=_execution_context(legacy))]

    assert legacy.interaction_contract == "legacy"
    assert "construct_reliable_plan_region" in names


def test_compiled_successor_uses_a_decision_packet_and_generated_batch_schema() -> None:
    context = _compiled_successor_context()
    contract = _submission_contract(context)

    assert contract is not None
    assert contract.interaction_contract == "decision-v1"
    expected = batch_decision_schema()
    expected["$defs"]["Batch"]["properties"]["requirements"]["items"]["enum"] = ["r1"]
    assert contract.outputs[0].content_json_schema == expected
    assert can_submit_graph_patch(context) is False

    prompt = _prompt_for_node(context)
    assert "Decision packet:" in prompt
    assert '"question": "How should the selected verified implementation batch proceed?"' in prompt
    assert '"bound_evidence"' in prompt
    assert '"available_choices": ["proceed", "revise_plan", "blocked"]' in prompt
    assert '"answer_schema"' in prompt
    assert '"implementation_notes"' in prompt
    packet, _ = json.JSONDecoder().raw_decode(prompt.removeprefix("Decision packet:\n"))
    assert packet["bound_evidence"]["feature_specification"] == {
        "availability": "available",
        "source_record_id": "routine-snapshot-record",
        "source_field": "value.dynamic_feature",
        "path": _FROZEN_FEATURE_SPEC_PATH,
        "content": _FROZEN_FEATURE_SPEC_CONTENT,
    }
    # One bound normative provenance ID is required; runtime bookkeeping still
    # must not leak into the answer contract or the model's mutation vocabulary.
    assert prompt.count("routine-snapshot-record") == 1
    prompt_without_task_provenance = prompt.replace("routine-snapshot-record", "", 1)
    for internal_or_legacy_term in (
        "routine-snapshot-record",
        "accepted-decision-plan",
        "plan-passed",
        "requirement-record-1",
        "planner-plan",
        "patch_id",
        "base_graph_position",
        "construct_reliable_plan_region",
        "submit_graph_patch",
        "plain submit",
    ):
        assert internal_or_legacy_term not in prompt_without_task_provenance

    summary = _prompt_summary_for_node(context)
    assert summary["packet_type"] == "decision_packet"
    assert summary["packet_keys"] == [
        "answer_schema",
        "available_choices",
        "bound_evidence",
        "question",
    ]
    assert summary["prompt_sections"] == [
        "decision_question",
        "bound_evidence",
        "available_choices",
        "answer_schema",
        "typed_submit",
    ]


def test_oversized_decision_packet_preserves_question_and_schema() -> None:
    packet = {
        "question": "REQUIRED QUESTION: choose an action",
        "bound_evidence": {"optional_example": "x" * 40_000},
        "available_choices": ["proceed", "blocked"],
        "answer_schema": {"type": "object", "required": ["disposition"]},
    }

    rendered = _bounded_json(packet)

    assert "REQUIRED QUESTION: choose an action" in rendered
    assert '"required": ["disposition"]' in rendered
    assert '"available_choices": ["proceed", "blocked"]' in rendered
    assert '"omitted_optional_sections"' in rendered
    assert len(rendered) <= 36_000


def test_decision_packet_reports_fully_omitted_optional_evidence() -> None:
    packet = {
        "question": "Q" * 100,
        "available_choices": ["a"],
        "answer_schema": {"type": "object"},
        "bound_evidence": {"optional": "x" * 500},
    }

    rendered = _bounded_decision_json(packet, max_chars=330)
    decoded = json.loads(rendered)

    assert decoded["bound_evidence"] == {}
    assert decoded["omitted_optional_sections"] == [
        {
            "section": "bound_evidence.optional",
            "original_chars": 502,
            "omitted_chars": 502,
        }
    ]
    with pytest.raises(
        InvalidExecutionContractError, match="cannot report omitted optional evidence"
    ):
        _bounded_decision_json(packet, max_chars=210)


def test_oversized_worker_context_preserves_work_result_contract() -> None:
    projection = _work_result_projection()
    node = dict(node_payload_view(projection, "worker-core"))
    node["task_context"] = "optional background " * 6_000
    context = GraphDispatchContext(
        run_id="run-1",
        node_id="worker-core",
        node_kind="worker",
        node_role="worker",
        node_payload=node,
        requirements=[],
        worktree_path="/tmp/worktree",
        lease_id="lease-1",
        lease_generation=1,
        execution_id="execution-1",
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
        graph_projection=projection,
        graph_events=[],
    )

    rendered = _prompt_for_node(context)

    assert "worker_result_contract: finish by submitting outputs.decision" in rendered
    assert "worker_result_evidence:" in rendered
    assert "worker_authority:" in rendered
    assert len(rendered) <= 60_000


def test_oversized_verification_packet_keeps_obligations_aliases_and_receipts() -> None:
    packet = {
        "question": "Verify each obligation for this exact candidate.",
        "available_choices": ["A", "B", "C", "D", "F"],
        "answer_schema": {"type": "object", "required": ["findings"]},
        "bound_evidence": {
            "semantic_stage": "final_audit",
            "candidate_record_ids": ["candidate-exact"],
            "obligations": [{"alias": "o1", "text": "Required condition"}],
            "mandatory_check_receipts": [{"receipt_id": "receipt-1", "status": "passed"}],
            "evidence_aliases": {"e1": "record-1"},
            "bound_records": {"example": "x" * 40_000},
        },
    }

    rendered = _bounded_decision_json(packet, max_chars=36_000, family="verification_decision")
    decoded = json.loads(rendered)

    assert decoded["question"] == packet["question"]
    assert decoded["answer_schema"] == packet["answer_schema"]
    for key in (
        "semantic_stage",
        "candidate_record_ids",
        "obligations",
        "mandatory_check_receipts",
        "evidence_aliases",
    ):
        assert decoded["bound_evidence"][key] == packet["bound_evidence"][key]
    assert decoded["bound_evidence"]["bound_records"]["truncated"] is True
    assert decoded["omitted_optional_sections"][0]["omitted_chars"] > 0
    assert len(rendered) <= 36_000


def test_oversized_correction_packet_keeps_scope_prohibitions_and_rejection_facts() -> None:
    packet = {
        "question": "What corrective action is allowed?",
        "available_choices": ["corrective_work", "escalate"],
        "answer_schema": {"type": "object", "required": ["disposition"]},
        "bound_evidence": {
            "scope": {"allowed_paths": ["src/"], "forbidden": ["network access"]},
            "selected_batch": {"batch_key": "batch-1"},
            "accepted_baseline": {"failed_check_record_ids": ["check-failed-1"]},
            "requirement_aliases": {"r1": "requirement-1"},
            "evidence_aliases": {"e1": "check-failed-1"},
            "planning_policy": {"remaining_horizons": 1},
            "check_policy": {"final_acceptance_is_runtime_owned": True},
            "optional_examples": "x" * 40_000,
        },
    }

    decoded = json.loads(
        _bounded_decision_json(packet, max_chars=36_000, family="correction_decision")
    )

    core = decoded["bound_evidence"]
    assert core["scope"] == packet["bound_evidence"]["scope"]
    assert core["selected_batch"] == packet["bound_evidence"]["selected_batch"]
    assert core["accepted_baseline"] == packet["bound_evidence"]["accepted_baseline"]
    assert core["requirement_aliases"] == packet["bound_evidence"]["requirement_aliases"]
    assert core["evidence_aliases"] == packet["bound_evidence"]["evidence_aliases"]
    assert core["check_policy"] == packet["bound_evidence"]["check_policy"]


def test_required_decision_core_that_cannot_fit_fails_closed() -> None:
    packet = {
        "question": "Question " + "x" * 500,
        "available_choices": ["A"],
        "answer_schema": {"type": "object", "required": ["x" * 500]},
        "bound_evidence": {"obligations": ["y" * 500]},
    }

    with pytest.raises(InvalidExecutionContractError, match="required decision"):
        _bounded_decision_json(packet, max_chars=200, family="verification_decision")


def test_shared_dispatch_tool_resolution_gives_decision_mode_precedence() -> None:
    assert resolve_dispatch_tools(
        node_kind="planner",
        node_role="planner",
        available_tools=[*_STALE_MUTATION_TOOLS, "read_evidence"],
        reliable_plan=True,
        decision_submission=True,
    ) == ("read_evidence",)


class _SentinelDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disposition: Literal["proceed"]
    implementation_notes: str
    canonical_schema_sentinel: str


@pytest.mark.asyncio
async def test_one_contract_propagates_a_generated_field_to_prompt_codex_and_fastmcp() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        calls.append(args)
        _SentinelDecision.model_validate(args["outputs"]["decision"])
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    contract = SubmissionContract(
        interaction_contract="decision-v1",
        outputs=(
            SubmissionOutputContract(
                port="decision",
                schema_name="SentinelDecision",
                semantic_role="not-used-for-classification",
                content_json_schema=_SentinelDecision.model_json_schema(),
            ),
        ),
    )
    canonical = submission_tool_input_schema(contract)
    context = _execution_context(contract)

    rendered = submission_prompt_instruction(contract)
    codex_prompt = build_codex_server_prompt(context)
    codex_submit = next(
        spec for spec in build_dynamic_tool_specs(context=context) if spec["name"] == "submit"
    )
    assert "canonical_schema_sentinel" in rendered
    assert "canonical_schema_sentinel" in codex_prompt
    assert codex_submit["inputSchema"] == canonical

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=_STALE_MUTATION_TOOLS,
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
        on_submit=on_submit,
        submission_contract=contract,
    )
    fastmcp_submit = next(tool for tool in await mcp.list_tools() if tool.name == "submit")
    assert fastmcp_submit.inputSchema == canonical
    valid = {
        "outputs": {
            "decision": {
                "disposition": "proceed",
                "implementation_notes": "",
                "canonical_schema_sentinel": "owned once",
            }
        }
    }
    await mcp.call_tool("submit", valid)
    invalid = {
        "outputs": {
            "decision": {
                "disposition": "proceed",
                "implementation_notes": "",
            }
        },
    }
    with pytest.raises(ToolError):
        await mcp.call_tool(
            "submit",
            invalid,
        )
    assert calls == [valid, invalid]


@pytest.mark.asyncio
async def test_decision_precedence_removes_stale_mutation_tools_and_sequences() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        raise AssertionError("decision catalog must not route graph mutation")

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        calls.append(args)
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    contract = _batch_decision_contract()
    context = _execution_context(contract)
    codex_names = [spec["name"] for spec in build_dynamic_tool_specs(context=context)]
    assert codex_names == ["submit"]

    codex_prompt = build_codex_server_prompt(context)
    claude_prompt = CLIAgent.build_prompt(context.prompt, context)
    for rendered in (codex_prompt, claude_prompt):
        assert "supplied question and bounded evidence" in rendered
        assert "**submit**(outputs=...)" in rendered
        assert "construct_reliable_plan_region" not in rendered
        assert "submit_graph_patch" not in rendered
        assert "update_checklist" not in rendered
        assert "plain submit" not in rendered.lower()
        assert "accepted construction" not in rendered.lower()

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=_STALE_MUTATION_TOOLS,
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
        on_submit=on_submit,
        submission_contract=contract,
    )
    assert {tool.name for tool in await mcp.list_tools()} == {"submit"}


_VALID = {
    "outputs": {
        "decision": {
            "disposition": "proceed",
            "implementation_notes": "Use the existing parser.",
        }
    }
}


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
        {**_VALID, "unexpected": True},
    ],
    ids=[
        "missing-branch-field",
        "unknown-disposition",
        "inner-extra",
        "unknown-output",
        "top-level-extra",
    ],
)
@pytest.mark.asyncio
async def test_codex_and_fastmcp_share_complete_submit_validation(
    arguments: dict[str, Any],
) -> None:
    callback_calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any] | SubmissionInvocation) -> SubmissionAcknowledgement:
        callback_calls.append(args.arguments if isinstance(args, SubmissionInvocation) else args)
        raise ValueError("authoritative decision ingress rejected the answer")

    contract = _batch_decision_contract()
    canonical = submission_tool_input_schema(contract)
    codex_submit = next(
        spec
        for spec in build_dynamic_tool_specs(context=_execution_context(contract))
        if spec["name"] == "submit"
    )
    assert codex_submit["inputSchema"] == canonical
    assert canonical["additionalProperties"] is False

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=_STALE_MUTATION_TOOLS,
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
        on_submit=on_submit,
        submission_contract=contract,
        submission_invocation_factory=lambda value: SubmissionInvocation(
            execution_id="execution-1",
            answer_attempt_id="attempt-1",
            transport_channel="claude_graph_mcp",
            transport_session_id="session-1",
            transport_request_id="request-1",
            arguments=value,
        ),
    )
    fastmcp_submit = next(tool for tool in await mcp.list_tools() if tool.name == "submit")
    assert fastmcp_submit.inputSchema == canonical

    codex_validator = Draft202012Validator(codex_submit["inputSchema"])
    with pytest.raises(JsonSchemaValidationError):
        codex_validator.validate(arguments)
    with pytest.raises(ToolError):
        await mcp.call_tool("submit", arguments)
    assert callback_calls == [arguments]


@pytest.mark.asyncio
async def test_fastmcp_closes_decision_ingress_after_noncorrectable_rejection() -> None:
    callback_calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any] | SubmissionInvocation) -> SubmissionAcknowledgement:
        arguments = args.arguments if isinstance(args, SubmissionInvocation) else args
        callback_calls.append(arguments)
        if len(callback_calls) == 1:
            raise SubmissionRejectedError(
                SubmissionAcknowledgement(
                    disposition="rejected",
                    message="correct the authored answer",
                    rejection_category="submission_format_rejected",
                )
            )
        raise SubmissionRejectedError(
            SubmissionAcknowledgement(
                disposition="rejected",
                message="decision answer budget exhausted",
                rejection_category="validation_environment_blocked",
            )
        )

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        on_submit=on_submit,
        submission_contract=_batch_decision_contract(),
        submission_invocation_factory=lambda value: SubmissionInvocation(
            execution_id="execution-1",
            answer_attempt_id=f"attempt-{len(callback_calls) + 1}",
            transport_channel="claude_graph_mcp",
            transport_session_id="session-1",
            transport_request_id=f"request-{len(callback_calls) + 1}",
            arguments=value,
        ),
    )

    with pytest.raises(ToolError):
        await mcp.call_tool("submit", _VALID)
    with pytest.raises(ToolError):
        await mcp.call_tool("submit", _VALID)
    with pytest.raises(ToolError, match="budget exhausted"):
        await mcp.call_tool("submit", _VALID)

    assert callback_calls == [_VALID, _VALID]


@pytest.mark.asyncio
async def test_codex_and_fastmcp_accept_the_same_valid_decision() -> None:
    callback_calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        callback_calls.append(args)
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    contract = _batch_decision_contract()
    canonical = submission_tool_input_schema(contract)
    context = _execution_context(contract)
    codex_submit = next(
        spec for spec in build_dynamic_tool_specs(context=context) if spec["name"] == "submit"
    )
    Draft202012Validator(codex_submit["inputSchema"]).validate(_VALID)

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=_STALE_MUTATION_TOOLS,
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
        on_submit=on_submit,
        submission_contract=contract,
    )
    await mcp.call_tool("submit", _VALID)

    assert codex_submit["inputSchema"] == canonical
    assert (
        next(tool for tool in await mcp.list_tools() if tool.name == "submit").inputSchema
        == canonical
    )
    assert callback_calls == [_VALID]


@pytest.mark.parametrize(
    "command_definition",
    [
        {"argv": ["tool", ""]},
        {"argv": [" ", "arg"], "cmd": "true"},
        {"argv": [], "command": "true"},
    ],
    ids=[
        "empty-trailing-argv",
        "invalid-argv-falls-back-to-cmd",
        "empty-argv-falls-back-to-command",
    ],
)
@pytest.mark.asyncio
async def test_codex_catalog_and_connected_fastmcp_accept_authoritative_command_forms(
    command_definition: dict[str, Any],
) -> None:
    callback_calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        callback_calls.append(args)
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    arguments = {
        "outputs": {
            "semantic_artifact": {
                "summary": "Preserve the accepted command invocation semantics.",
                "batches": [
                    {
                        "key": "command-schema",
                        "objective": "Keep discovery transport aligned with dispatch.",
                        "scope": ["src/orchestrator/graph/command_bindings.py"],
                        "requirements": ["r1"],
                        "acceptance": ["Both decision transports accept the plan."],
                        "checks": [
                            {
                                "name": "authoritative command form",
                                "command_definition": command_definition,
                            }
                        ],
                    }
                ],
            }
        }
    }
    contract = _implementation_plan_contract()
    canonical = submission_tool_input_schema(contract)
    codex_submit = next(
        spec
        for spec in build_dynamic_tool_specs(context=_execution_context(contract))
        if spec["name"] == "submit"
    )
    assert codex_submit["inputSchema"] == canonical
    Draft202012Validator(codex_submit["inputSchema"]).validate(arguments)

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        on_submit=on_submit,
        submission_contract=contract,
    )
    async with create_connected_server_and_client_session(mcp) as client:
        listed = await client.list_tools()
        fastmcp_submit = next(tool for tool in listed.tools if tool.name == "submit")
        assert fastmcp_submit.inputSchema == canonical

        result = await client.call_tool("submit", arguments)

    assert result.isError is False
    first_content = result.content[0]
    assert isinstance(first_content, TextContent)
    acknowledgement = SubmissionAcknowledgement.model_validate_json(first_content.text)
    assert acknowledgement.disposition == "durably_staged"
    assert acknowledgement.message == "staged"
    assert callback_calls == [arguments]


@pytest.mark.asyncio
async def test_decision_adapter_applies_schema_and_validation_through_mcp_protocol() -> None:
    callback_calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        callback_calls.append(args)
        if "unexpected" in args:
            raise ValueError("authoritative decision ingress rejected the answer")
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    contract = _batch_decision_contract()
    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        on_submit=on_submit,
        submission_contract=contract,
    )

    async with create_connected_server_and_client_session(mcp) as client:
        listed = await client.list_tools()
        submit = next(tool for tool in listed.tools if tool.name == "submit")
        assert submit.inputSchema == submission_tool_input_schema(contract)

        invalid_result = await client.call_tool("submit", {**_VALID, "unexpected": True})
        assert invalid_result.isError is True
        assert callback_calls == [{**_VALID, "unexpected": True}]

        valid_result = await client.call_tool("submit", _VALID)
        assert valid_result.isError is False
        assert callback_calls == [{**_VALID, "unexpected": True}, _VALID]


@pytest.mark.asyncio
async def test_mcp_submission_identity_uses_transport_request_id() -> None:
    invocations: list[SubmissionInvocation] = []

    async def on_submit_graph_patch(_payload: dict[str, Any]) -> str:
        return "unused"

    async def on_submit(
        submission: dict[str, Any] | SubmissionInvocation,
    ) -> SubmissionAcknowledgement:
        assert isinstance(submission, SubmissionInvocation)
        invocations.append(submission)
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        on_submit=on_submit,
        submission_contract=_batch_decision_contract(),
        submission_invocation_factory=lambda arguments: SubmissionInvocation(
            execution_id="execution-1",
            answer_attempt_id="placeholder",
            transport_channel="claude_graph_mcp",
            transport_session_id="graph-session-1",
            transport_request_id="payload-derived-fallback",
            arguments=arguments,
        ),
    )

    async with create_connected_server_and_client_session(mcp) as client:
        first = await client.call_tool("submit", _VALID)
        second = await client.call_tool("submit", _VALID)

    assert first.isError is False
    assert second.isError is False

    assert len(invocations) == 2
    assert invocations[0].transport_request_id != invocations[1].transport_request_id
    assert invocations[0].answer_attempt_id != invocations[1].answer_attempt_id
