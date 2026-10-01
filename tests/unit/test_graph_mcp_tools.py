"""Unit tests for the per-execution graph MCP tool server builder."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from orchestrator.graph import (
    BATCH_DECISION_SCHEMA_ID,
    BATCH_DECISION_SCHEMA_VERSION,
    batch_decision_schema,
    canonical_decision_answer,
)
from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server
from orchestrator.graph_runtime.dispatch import _AgentExecutionSession
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionOutputContract,
    GRADE_TOOL,
    REQUEST_CLARIFICATION_TOOL,
    SUBMIT_TOOL,
    SUBMIT_GRAPH_PATCH_TOOL,
    build_dynamic_tool_specs,
    submission_tool_input_schema,
)
from orchestrator.runners.types import ExecutionContext


async def _tool_names(mcp: FastMCP) -> set[str]:
    return {tool.name for tool in await mcp.list_tools()}


async def test_builder_server_has_submit_graph_patch_and_macro_tools_but_not_grade() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    names = await _tool_names(mcp)
    assert "submit_graph_patch" in names
    assert "create_work_region" in names
    assert "attach_verifier" in names
    assert "graph_grade" not in names


async def test_verifier_server_has_graph_grade_tool() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_grade(req_id: str, grade: str, grade_reason: str | None) -> None:
        return None

    mcp = build_graph_mcp_server(on_submit_graph_patch, on_grade)
    assert GRADE_TOOL.aliases[0] in await _tool_names(mcp)


async def test_worker_server_routes_clarification_through_execution_callback() -> None:
    questions: list[str] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_request_clarification(question: str) -> str:
        questions.append(question)
        return '{"status":"awaiting_user_input"}'

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["request_clarification"],
        on_request_clarification=on_request_clarification,
    )
    assert await _tool_names(mcp) == {REQUEST_CLARIFICATION_TOOL.name}
    result = await mcp.call_tool(
        "request_clarification",
        {"question": "Which audience?"},
    )
    assert questions == ["Which audience?"]
    assert any("awaiting_user_input" in str(item) for item in result)


async def test_fastmcp_patch_and_grade_calls_honor_execution_admission() -> None:
    mutations: list[str] = []

    async def deny_mutation(operation: str) -> None:
        raise ValueError(f"submission is already staged; {operation} is not permitted")

    async def patch_handler(_payload: dict[str, Any]) -> str:
        mutations.append("patch")
        return "accepted"

    async def clarify(*_args: Any) -> str:
        mutations.append("clarification")
        return "pending"

    session = _AgentExecutionSession(
        context=object(),
        runner=object(),
        managed=True,
        execution_task=None,
        request_clarification=clarify,
        on_agent_output=None,
        admission_check=deny_mutation,
        submit_graph_patch_handler=patch_handler,
    )
    mcp = build_graph_mcp_server(
        session.on_submit_graph_patch,
        session.on_grade,
        allowed_tools=[
            "submit_graph_patch",
            GRADE_TOOL.aliases[0],
            REQUEST_CLARIFICATION_TOOL.name,
        ],
        on_request_clarification=session.on_request_clarification,
    )

    with pytest.raises(ToolError, match="already staged"):
        await mcp.call_tool(
            "submit_graph_patch",
            {"patch_id": "late", "base_graph_position": 1, "ops": []},
        )
    with pytest.raises(ToolError, match="already staged"):
        await mcp.call_tool("graph_grade", {"req_id": "R-01", "grade": "A"})
    with pytest.raises(ToolError, match="already staged"):
        await mcp.call_tool("request_clarification", {"question": "Late question"})

    assert session.grades == []
    assert mutations == []


@pytest.mark.parametrize(
    ("disposition", "message"),
    [
        ("rejected", "submission rejected: acceptance command failed"),
        ("durably_staged", "durably staged; pending runner completion and not yet accepted"),
        ("finalized_accepted", "submission is durably finalized and accepted"),
    ],
)
async def test_semantic_worker_server_exposes_three_way_submit_acknowledgement(
    disposition: str,
    message: str,
) -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        calls.append(args)
        return SubmissionAcknowledgement.model_validate(
            {
                "disposition": disposition,
                "message": message,
                "execution_id": "execution-1",
                "graph_position": 12,
            }
        )

    contract = SubmissionContract(
        outputs=(
            SubmissionOutputContract(
                port="semantic_artifact",
                schema_name="SemanticArtifact",
                semantic_schema_id="plan",
                semantic_schema_version=1,
                semantic_role="implementation_plan",
                content_json_schema={
                    "type": "object",
                    "required": ["batches"],
                    "properties": {"batches": {"type": "array"}},
                },
            ),
        )
    )
    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=[],
        on_submit=on_submit,
        submission_contract=contract,
    )

    assert await _tool_names(mcp) == {"submit"}
    submit_tool = next(tool for tool in await mcp.list_tools() if tool.name == "submit")
    assert submit_tool.inputSchema["title"] == "submitArguments"
    assert "additionalProperties" not in submit_tool.inputSchema
    assert submit_tool.inputSchema["required"] == ["outputs"]
    outputs_schema = submit_tool.inputSchema["properties"]["outputs"]
    assert outputs_schema["required"] == ["semantic_artifact"]
    assert outputs_schema["additionalProperties"] is False
    assert outputs_schema["properties"]["semantic_artifact"] == {
        "type": "object",
        "required": ["batches"],
        "properties": {"batches": {"type": "array"}},
    }
    result = await mcp.call_tool(
        "submit",
        {
            "outputs": {"semantic_artifact": {"batches": [{"batch_id": "b1"}]}},
            "legacy_extra": True,
        },
    )
    assert calls == [
        {
            "outputs": {"semantic_artifact": {"batches": [{"batch_id": "b1"}]}},
            "legacy_extra": True,
        }
    ]
    rendered = " ".join(str(item) for item in result)
    assert disposition in rendered
    assert message in rendered


async def test_decision_submit_schema_is_self_contained_and_matches_codex_contract() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_submit(args: dict[str, Any]) -> SubmissionAcknowledgement:
        calls.append(args)
        canonical_decision_answer("batch_decision", args["outputs"]["decision"])
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="staged",
            execution_id="execution-1",
            graph_position=12,
        )

    contract = SubmissionContract(
        interaction_contract="decision-v1",
        outputs=(
            SubmissionOutputContract(
                port="decision",
                schema_name="BatchDecision",
                semantic_schema_id=BATCH_DECISION_SCHEMA_ID,
                semantic_schema_version=BATCH_DECISION_SCHEMA_VERSION,
                semantic_role="batch_decision",
                content_json_schema=batch_decision_schema(),
            ),
        ),
    )
    canonical = submission_tool_input_schema(contract)
    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=[],
        on_submit=on_submit,
        submission_contract=contract,
    )
    submit_tool = next(tool for tool in await mcp.list_tools() if tool.name == "submit")

    assert submit_tool.inputSchema == SUBMIT_TOOL.input_schema(contract)
    assert submit_tool.inputSchema["required"] == canonical["required"]
    assert submit_tool.inputSchema["properties"]["outputs"]["required"] == ["decision"]
    assert (
        submit_tool.inputSchema["properties"]["outputs"]["properties"]["decision"]
        == canonical["properties"]["outputs"]["properties"]["decision"]
    )
    assert '"$ref"' not in str(submit_tool.inputSchema)
    valid = {
        "outputs": {
            "decision": {
                "disposition": "proceed",
                "implementation_notes": "Implement the selected batch.",
            }
        }
    }
    await mcp.call_tool("submit", valid)
    invalid = {"outputs": {"decision": {"disposition": "invented"}}}
    assert calls == [valid]
    with pytest.raises(ToolError, match="disposition"):
        await mcp.call_tool(
            "submit",
            invalid,
        )
    assert calls == [valid, invalid]


async def test_verifier_empty_allowlist_does_not_expose_planner_macros() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_grade(req_id: str, grade: str, grade_reason: str | None) -> None:
        return None

    mcp = build_graph_mcp_server(
        on_submit_graph_patch,
        on_grade,
        allowed_tools=[],
    )

    assert await _tool_names(mcp) == {"graph_grade"}


async def test_submit_graph_patch_tool_calls_the_closure() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "graph patch p1 accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "submit_graph_patch",
        {"patch_id": "p1", "base_graph_position": 1, "ops": []},
    )
    assert calls == [{"patch_id": "p1", "base_graph_position": 1, "ops": []}]
    assert any("accepted" in str(item) for item in result)


async def test_submit_graph_patch_advertises_typed_flat_envelope_without_defaults() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "submit_graph_patch")
    schema = tool.inputSchema

    assert schema == SUBMIT_GRAPH_PATCH_TOOL.input_schema()
    assert schema["required"] == ["patch_id", "base_graph_position"]
    assert "patch" not in schema["properties"]
    assert schema["properties"]["patch_id"]["type"] == "string"
    assert schema["properties"]["base_graph_position"]["type"] == "integer"
    assert schema["properties"]["ops"]["type"] == "array"
    assert schema["properties"]["macro_invocations"]["type"] == "array"
    assert schema["properties"]["rationale_record_id"]["type"] == "string"
    assert all(
        "default" not in property_schema for property_schema in schema["properties"].values()
    )
    assert "omitted" not in str(schema).lower()


async def test_submit_graph_patch_preserves_atomic_macro_invocation_order() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "graph patch skeleton accepted"

    invocations = [
        {"macro": "create_discovery_region", "args": {"region_id": "discovery"}},
        {"macro": "create_plan_verification", "args": {"region_id": "verification"}},
        {"macro": "create_successor_planner", "args": {"region_id": "successor"}},
    ]
    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "submit_graph_patch",
        {
            "patch_id": "skeleton",
            "base_graph_position": 7,
            "macro_invocations": invocations,
        },
    )

    assert calls == [
        {
            "patch_id": "skeleton",
            "base_graph_position": 7,
            "macro_invocations": invocations,
        }
    ]
    assert any("accepted" in str(item) for item in result)


async def test_submit_graph_patch_preserves_explicit_null_ops() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "rejected"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    await mcp.call_tool(
        "submit_graph_patch",
        {
            "patch_id": "p-null",
            "base_graph_position": 7,
            "ops": None,
            "macro_invocations": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p-null",
            "base_graph_position": 7,
            "ops": None,
            "macro_invocations": None,
            "rationale_record_id": None,
        }
    ]


async def test_create_work_region_tool_normalizes_and_calls_the_closure() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "graph patch p1 accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    await mcp.call_tool(
        "create_work_region",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [{"macro": "create_work_region", "args": {"region_id": "r1"}}],
        }
    ]


async def test_create_work_region_uses_catalog_schema_and_preserves_null_optionals() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_work_region")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_work_region"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "region_id"]
    assert tool.inputSchema["additionalProperties"] is False

    await mcp.call_tool(
        "create_work_region",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    await mcp.call_tool(
        "create_work_region",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "worker_id": None,
        },
    )

    assert calls[0]["macro_invocations"][0]["args"] == {"region_id": "r1"}
    assert calls[1]["macro_invocations"][0]["args"] == {
        "region_id": "r1",
        "worker_id": None,
    }


async def test_create_work_region_rejects_extra_fields_and_can_be_unauthorized() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    with pytest.raises(ToolError, match="unexpected argument"):
        await mcp.call_tool(
            "create_work_region",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "r1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_work_region" not in await _tool_names(restricted)


async def test_create_corrective_region_uses_catalog_schema_and_routes_evidence() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_corrective_region")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Repair the graph.",
        requirements=[],
        node_kind="planner",
        node_role="gap_planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_corrective_region"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "region_id"]
    assert "failed_verification_source_node_id" in tool.inputSchema["properties"]

    await mcp.call_tool(
        "create_corrective_region",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "worker_id": None,
            "failed_verification_source_node_id": "verification-node",
            "failed_check_source_node_ids": ["check-node"],
            "failed_verification_record_id": "verification-record",
            "failed_check_record_ids": ["check-record"],
            "classified_gap_record_id": "gap-record",
            "base_snapshot_selection": "accepted_region",
            "base_snapshot_region_id": "accepted-region",
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_corrective_region",
                    "args": {
                        "region_id": "r1",
                        "worker_id": None,
                        "failed_verification_source_node_id": "verification-node",
                        "failed_check_source_node_ids": ["check-node"],
                        "failed_verification_record_id": "verification-record",
                        "failed_check_record_ids": ["check-record"],
                        "classified_gap_record_id": "gap-record",
                        "base_snapshot_selection": "accepted_region",
                        "base_snapshot_region_id": "accepted-region",
                    },
                }
            ],
        }
    ]


async def test_create_corrective_region_routes_missing_evidence_and_can_be_unauthorized() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "graph patch p1 rejected: corrective region requires evidence"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "create_corrective_region",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {"macro": "create_corrective_region", "args": {"region_id": "r1"}}
            ],
        }
    ]
    assert "corrective region requires evidence" in str(result)

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_corrective_region" not in await _tool_names(restricted)


async def test_attach_verifier_uses_catalog_schema_and_preserves_optional_configuration() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "attach_verifier")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "attach_verifier"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "region_id"]
    assert "candidate_id" not in tool.inputSchema["properties"]

    await mcp.call_tool(
        "attach_verifier",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    await mcp.call_tool(
        "attach_verifier",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "candidate_source_node_id": None,
            "worker_id": None,
            "verifier_id": None,
            "edge_id": None,
            "rubric": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [{"macro": "attach_verifier", "args": {"region_id": "r1"}}],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "attach_verifier",
                    "args": {
                        "region_id": "r1",
                        "candidate_source_node_id": None,
                        "worker_id": None,
                        "verifier_id": None,
                        "edge_id": None,
                        "rubric": None,
                    },
                }
            ],
        },
    ]


async def test_attach_verifier_preserves_mcp_error_and_result_envelopes() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "attach_verifier",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool attach_verifier"):
        await mcp.call_tool(
            "attach_verifier",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "r1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "attach_verifier" not in await _tool_names(restricted)


async def test_attach_check_uses_catalog_schema_and_preserves_check_arguments() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "attach_check")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "attach_check"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "region_id"]
    assert tool.inputSchema["properties"]["check_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }

    await mcp.call_tool(
        "attach_check",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "command_definition": {"id": "check-1", "argv": ["true"]},
        },
    )
    await mcp.call_tool(
        "attach_check",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "check_id": None,
            "node_id": None,
            "evidence_source_node_id": None,
            "verifier_id": None,
            "edge_id": None,
            "role": None,
            "evidence_source_port": None,
            "command_definition": None,
            "command_binding": "dynamic_feature_acceptance",
            "hidden_oracle_command": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "attach_check",
                    "args": {
                        "region_id": "r1",
                        "command_definition": {"id": "check-1", "argv": ["true"]},
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "attach_check",
                    "args": {
                        "region_id": "r1",
                        "check_id": None,
                        "node_id": None,
                        "evidence_source_node_id": None,
                        "verifier_id": None,
                        "edge_id": None,
                        "role": None,
                        "evidence_source_port": None,
                        "command_definition": None,
                        "command_binding": "dynamic_feature_acceptance",
                        "hidden_oracle_command": None,
                    },
                }
            ],
        },
    ]


async def test_attach_check_preserves_mcp_envelopes_and_authorization() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "attach_check",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "command_definition": {"id": "check-1", "argv": ["true"]},
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool attach_check"):
        await mcp.call_tool(
            "attach_check",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "r1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "attach_check" not in await _tool_names(restricted)


async def test_create_gap_planner_uses_catalog_bindings_and_preserves_nulls() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_gap_planner")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_gap_planner"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "region_id"]
    assert {
        "node_id",
        "evidence_source_node_id",
        "verifier_id",
        "edge_id",
        "evidence_source_port",
    }.issubset(tool.inputSchema["properties"])

    await mcp.call_tool(
        "create_gap_planner",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    await mcp.call_tool(
        "create_gap_planner",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "r1",
            "node_id": None,
            "evidence_source_node_id": None,
            "verifier_id": None,
            "edge_id": None,
            "evidence_source_port": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [{"macro": "create_gap_planner", "args": {"region_id": "r1"}}],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_gap_planner",
                    "args": {
                        "region_id": "r1",
                        "node_id": None,
                        "evidence_source_node_id": None,
                        "verifier_id": None,
                        "edge_id": None,
                        "evidence_source_port": None,
                    },
                }
            ],
        },
    ]


async def test_create_gap_planner_preserves_mcp_envelopes_and_authorization() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "create_gap_planner",
        {"patch_id": "p1", "base_graph_position": 1, "region_id": "r1"},
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_gap_planner"):
        await mcp.call_tool(
            "create_gap_planner",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "r1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_gap_planner" not in await _tool_names(restricted)


async def test_create_join_uses_catalog_schema_and_preserves_order_and_nulls() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_join")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_join"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "join_id"]
    assert tool.inputSchema["properties"]["role"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["sources"]["anyOf"][0]["items"]["required"] == ["node_id"]

    await mcp.call_tool(
        "create_join",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "join_id": "join-1",
            "sources": [
                {"node_id": "source-2", "port": "verification_report"},
                {"node_id": "source-1", "port": "candidate"},
            ],
            "role": "fan_out_join",
        },
    )
    await mcp.call_tool(
        "create_join",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "join_id": "join-2",
            "source_ids": None,
            "sources": None,
            "role": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_join",
                    "args": {
                        "join_id": "join-1",
                        "sources": [
                            {"node_id": "source-2", "port": "verification_report"},
                            {"node_id": "source-1", "port": "candidate"},
                        ],
                        "role": "fan_out_join",
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_join",
                    "args": {
                        "join_id": "join-2",
                        "source_ids": None,
                        "sources": None,
                        "role": None,
                    },
                }
            ],
        },
    ]


async def test_create_join_preserves_mcp_envelopes_and_authorization() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "create_join",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "join_id": "join-1",
            "source_ids": ["source-1", "source-2"],
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_join"):
        await mcp.call_tool(
            "create_join",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "join_id": "join-1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_join" not in await _tool_names(restricted)


async def test_request_gate_uses_catalog_schema_and_preserves_gate_payload() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "request_gate")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "request_gate"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position"]
    assert {
        "gate_id",
        "node_id",
        "kind",
        "reason",
        "decision_type",
        "options",
        "default_option",
        "requested_authority",
        "target_node_id",
        "target_region_id",
        "expires_at",
    }.issubset(tool.inputSchema["properties"])

    await mcp.call_tool(
        "request_gate",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "gate_id": "gate-review",
            "node_id": None,
            "kind": "human_gate",
            "reason": "Review widened tool access.",
            "decision_type": "approval",
            "options": ["approve", "reject", "defer"],
            "default_option": "defer",
            "target_node_id": "worker-1",
            "target_region_id": None,
            "rationale_record_id": None,
        },
    )
    await mcp.call_tool(
        "request_gate",
        {"patch_id": "p1", "base_graph_position": 1, "gate_id": "gate-minimal"},
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "request_gate",
                    "args": {
                        "gate_id": "gate-review",
                        "node_id": None,
                        "kind": "human_gate",
                        "reason": "Review widened tool access.",
                        "decision_type": "approval",
                        "options": ["approve", "reject", "defer"],
                        "default_option": "defer",
                        "target_node_id": "worker-1",
                        "target_region_id": None,
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [{"macro": "request_gate", "args": {"gate_id": "gate-minimal"}}],
        },
    ]


async def test_request_gate_preserves_mcp_envelopes_and_authorization() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "request_gate",
        {"patch_id": "p1", "base_graph_position": 1, "gate_id": "gate-1"},
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool request_gate"):
        await mcp.call_tool(
            "request_gate",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "gate_id": "gate-1",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "request_gate" not in await _tool_names(restricted)


async def test_retire_or_supersede_uses_catalog_and_preserves_retirement_modes() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "retire_or_supersede")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Repair the graph.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "retire_or_supersede"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == ["patch_id", "base_graph_position", "target_id"]
    assert tool.inputSchema["properties"]["action"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["replacement_ops"]["anyOf"][0]["type"] == "array"

    await mcp.call_tool(
        "retire_or_supersede",
        {
            "patch_id": "p-retire",
            "base_graph_position": 4,
            "target_id": "node-old",
            "action": "retire",
        },
    )
    await mcp.call_tool(
        "retire_or_supersede",
        {
            "patch_id": "p-supersede",
            "base_graph_position": 5,
            "target_id": "node-old",
            "action": "supersede",
            "replacement_ops": [{"op": "create_node", "node": {"node_id": "node-new"}}],
            "rationale_record_id": "record-1",
        },
    )
    await mcp.call_tool(
        "retire_or_supersede",
        {
            "patch_id": "p-null",
            "base_graph_position": 6,
            "target_id": "node-old",
            "action": None,
            "replacement_ops": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p-retire",
            "base_graph_position": 4,
            "macro_invocations": [
                {
                    "macro": "retire_or_supersede",
                    "args": {"target_id": "node-old", "action": "retire"},
                }
            ],
        },
        {
            "patch_id": "p-supersede",
            "base_graph_position": 5,
            "rationale_record_id": "record-1",
            "macro_invocations": [
                {
                    "macro": "retire_or_supersede",
                    "args": {
                        "target_id": "node-old",
                        "action": "supersede",
                        "replacement_ops": [{"op": "create_node", "node": {"node_id": "node-new"}}],
                    },
                }
            ],
        },
        {
            "patch_id": "p-null",
            "base_graph_position": 6,
            "macro_invocations": [
                {
                    "macro": "retire_or_supersede",
                    "args": {
                        "target_id": "node-old",
                        "action": None,
                        "replacement_ops": None,
                    },
                }
            ],
        },
    ]


async def test_retire_or_supersede_preserves_mcp_envelopes_and_authorization() -> None:
    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    result = await mcp.call_tool(
        "retire_or_supersede",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "target_id": "node-1",
            "action": "retire",
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool retire_or_supersede"):
        await mcp.call_tool(
            "retire_or_supersede",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "target_id": "node-1",
                "action": "retire",
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "retire_or_supersede" not in await _tool_names(restricted)


async def test_create_discovery_region_uses_catalog_and_preserves_authoring_surface() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_discovery_region")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Discover the repository.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_discovery_region"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == [
        "patch_id",
        "base_graph_position",
        "region_id",
        "semantic_schema_id",
        "semantic_schema_version",
        "objective",
        "acceptance",
    ]
    assert tool.inputSchema["properties"]["worker_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["requirement_source_node_ids"] == {
        "items": {"type": "string"},
        "type": "array",
    }

    await mcp.call_tool(
        "create_discovery_region",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "discovery-1",
            "semantic_schema_id": "schema.discovery",
            "semantic_schema_version": 1,
            "objective": "Inspect repository structure",
            "acceptance": ["record findings"],
        },
    )
    await mcp.call_tool(
        "create_discovery_region",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "discovery-2",
            "semantic_schema_id": "schema.discovery",
            "semantic_schema_version": 1,
            "objective": "Inspect changed files",
            "acceptance": ["record findings", "preserve repository state"],
            "worker_id": None,
            "requirement_source_node_ids": ["requirement-1"],
            "rationale_record_id": "record-1",
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_discovery_region",
                    "args": {
                        "region_id": "discovery-1",
                        "semantic_schema_id": "schema.discovery",
                        "semantic_schema_version": 1,
                        "objective": "Inspect repository structure",
                        "acceptance": ["record findings"],
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "rationale_record_id": "record-1",
            "macro_invocations": [
                {
                    "macro": "create_discovery_region",
                    "args": {
                        "region_id": "discovery-2",
                        "semantic_schema_id": "schema.discovery",
                        "semantic_schema_version": 1,
                        "objective": "Inspect changed files",
                        "acceptance": ["record findings", "preserve repository state"],
                        "worker_id": None,
                        "requirement_source_node_ids": ["requirement-1"],
                    },
                }
            ],
        },
    ]

    result = await mcp.call_tool(
        "create_discovery_region",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "discovery-3",
            "semantic_schema_id": "schema.discovery",
            "semantic_schema_version": 1,
            "objective": "Inspect repository structure",
            "acceptance": ["record findings"],
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_discovery_region"):
        await mcp.call_tool(
            "create_discovery_region",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "discovery-4",
                "semantic_schema_id": "schema.discovery",
                "semantic_schema_version": 1,
                "objective": "Inspect repository structure",
                "acceptance": ["record findings"],
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_discovery_region" not in await _tool_names(restricted)


async def test_create_plan_verification_uses_catalog_and_preserves_authoring_surface() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_plan_verification")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Verify the plan.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_plan_verification"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == [
        "patch_id",
        "base_graph_position",
        "region_id",
        "semantic_schema_id",
        "semantic_schema_version",
        "objective",
        "acceptance",
        "artifact_source_node_id",
        "rubric",
    ]
    assert tool.inputSchema["properties"]["verifier_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["requirement_source_node_ids"] == {
        "items": {"type": "string"},
        "type": "array",
    }

    await mcp.call_tool(
        "create_plan_verification",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "verification-1",
            "artifact_source_node_id": "plan-node-1",
            "semantic_schema_id": "schema.plan",
            "semantic_schema_version": 1,
            "objective": "Verify the implementation plan",
            "acceptance": ["all batches are mapped"],
            "rubric": ["complete", "traceable"],
        },
    )
    await mcp.call_tool(
        "create_plan_verification",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "verification-2",
            "artifact_source_node_id": "plan-node-1",
            "semantic_schema_id": "schema.plan",
            "semantic_schema_version": 1,
            "objective": "Verify the amended plan",
            "acceptance": ["all batches are mapped", "dependencies are ordered"],
            "rubric": ["complete", "traceable"],
            "verifier_id": "verifier-1",
            "requirement_source_node_ids": ["requirement-1"],
            "rationale_record_id": "record-1",
        },
    )
    await mcp.call_tool(
        "create_plan_verification",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "verification-3",
            "artifact_source_node_id": "plan-node-1",
            "semantic_schema_id": "schema.plan",
            "semantic_schema_version": 1,
            "objective": "Verify the unchanged plan",
            "acceptance": ["all batches are mapped"],
            "rubric": ["complete", "traceable"],
            "verifier_id": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_plan_verification",
                    "args": {
                        "region_id": "verification-1",
                        "artifact_source_node_id": "plan-node-1",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "objective": "Verify the implementation plan",
                        "acceptance": ["all batches are mapped"],
                        "rubric": ["complete", "traceable"],
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "rationale_record_id": "record-1",
            "macro_invocations": [
                {
                    "macro": "create_plan_verification",
                    "args": {
                        "region_id": "verification-2",
                        "artifact_source_node_id": "plan-node-1",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "objective": "Verify the amended plan",
                        "acceptance": ["all batches are mapped", "dependencies are ordered"],
                        "rubric": ["complete", "traceable"],
                        "verifier_id": "verifier-1",
                        "requirement_source_node_ids": ["requirement-1"],
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_plan_verification",
                    "args": {
                        "region_id": "verification-3",
                        "artifact_source_node_id": "plan-node-1",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "objective": "Verify the unchanged plan",
                        "acceptance": ["all batches are mapped"],
                        "rubric": ["complete", "traceable"],
                        "verifier_id": None,
                    },
                }
            ],
        },
    ]

    result = await mcp.call_tool(
        "create_plan_verification",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "verification-4",
            "artifact_source_node_id": "plan-node-1",
            "semantic_schema_id": "schema.plan",
            "semantic_schema_version": 1,
            "objective": "Verify the implementation plan",
            "acceptance": ["all batches are mapped"],
            "rubric": ["complete", "traceable"],
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_plan_verification"):
        await mcp.call_tool(
            "create_plan_verification",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "verification-5",
                "artifact_source_node_id": "plan-node-1",
                "semantic_schema_id": "schema.plan",
                "semantic_schema_version": 1,
                "objective": "Verify the implementation plan",
                "acceptance": ["all batches are mapped"],
                "rubric": ["complete", "traceable"],
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_plan_verification" not in await _tool_names(restricted)


async def test_create_successor_planner_uses_catalog_and_preserves_authoring_surface() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_successor_planner")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Plan the successor.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_successor_planner"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == [
        "patch_id",
        "base_graph_position",
        "region_id",
        "evidence_source_node_id",
        "evidence_source_port",
        "planning_horizon",
    ]
    assert tool.inputSchema["properties"]["node_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["requirement_source_node_ids"] == {
        "items": {"type": "string"},
        "type": "array",
    }

    await mcp.call_tool(
        "create_successor_planner",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "successor-1",
            "evidence_source_node_id": "evidence-1",
            "evidence_source_port": "semantic_artifact",
            "planning_horizon": 2,
        },
    )
    await mcp.call_tool(
        "create_successor_planner",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "successor-2",
            "evidence_source_node_id": "evidence-1",
            "evidence_source_port": "verification_report",
            "planning_horizon": 1,
            "node_id": "planner-2",
            "semantic_schema_id": "schema.plan",
            "semantic_schema_version": 1,
            "plan_source_node_id": "plan-1",
            "plan_verification_source_node_id": "verification-1",
            "requirement_source_node_ids": ["requirement-1"],
            "rationale_record_id": "record-1",
        },
    )
    await mcp.call_tool(
        "create_successor_planner",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "successor-3",
            "evidence_source_node_id": "evidence-1",
            "evidence_source_port": "semantic_artifact",
            "planning_horizon": 1,
            "node_id": None,
            "semantic_schema_id": None,
            "semantic_schema_version": None,
            "plan_source_node_id": None,
            "plan_verification_source_node_id": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_successor_planner",
                    "args": {
                        "region_id": "successor-1",
                        "evidence_source_node_id": "evidence-1",
                        "evidence_source_port": "semantic_artifact",
                        "planning_horizon": 2,
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "rationale_record_id": "record-1",
            "macro_invocations": [
                {
                    "macro": "create_successor_planner",
                    "args": {
                        "region_id": "successor-2",
                        "evidence_source_node_id": "evidence-1",
                        "evidence_source_port": "verification_report",
                        "planning_horizon": 1,
                        "node_id": "planner-2",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "plan_source_node_id": "plan-1",
                        "plan_verification_source_node_id": "verification-1",
                        "requirement_source_node_ids": ["requirement-1"],
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_successor_planner",
                    "args": {
                        "region_id": "successor-3",
                        "evidence_source_node_id": "evidence-1",
                        "evidence_source_port": "semantic_artifact",
                        "planning_horizon": 1,
                        "node_id": None,
                        "semantic_schema_id": None,
                        "semantic_schema_version": None,
                        "plan_source_node_id": None,
                        "plan_verification_source_node_id": None,
                    },
                }
            ],
        },
    ]

    result = await mcp.call_tool(
        "create_successor_planner",
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "region_id": "successor-4",
            "evidence_source_node_id": "evidence-1",
            "evidence_source_port": "semantic_artifact",
            "planning_horizon": 1,
        },
    )
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_successor_planner"):
        await mcp.call_tool(
            "create_successor_planner",
            {
                "patch_id": "p1",
                "base_graph_position": 1,
                "region_id": "successor-5",
                "evidence_source_node_id": "evidence-1",
                "evidence_source_port": "semantic_artifact",
                "planning_horizon": 1,
                "unexpected": True,
            },
        )

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_successor_planner" not in await _tool_names(restricted)


async def test_create_effectful_batch_uses_catalog_and_preserves_authoring_surface() -> None:
    calls: list[dict[str, Any]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    mcp = build_graph_mcp_server(on_submit_graph_patch, None)
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "create_effectful_batch")
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Implement the batch.",
        requirements=[],
        node_kind="planner",
        node_role="planner",
    )
    codex_schema = next(
        spec["inputSchema"]
        for spec in build_dynamic_tool_specs(context=context)
        if spec["name"] == "create_effectful_batch"
    )

    assert tool.inputSchema == codex_schema
    assert tool.inputSchema["required"] == [
        "patch_id",
        "base_graph_position",
        "region_id",
        "semantic_schema_id",
        "semantic_schema_version",
        "objective",
        "acceptance",
        "batch_id",
        "plan_source_node_id",
        "plan_verification_source_node_id",
        "checks",
        "rubric",
        "planning_horizon",
    ]
    assert tool.inputSchema["properties"]["worker_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["accepted_plan_amendment_record_id"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert tool.inputSchema["properties"]["requirement_source_node_ids"] == {
        "items": {"type": "string"},
        "type": "array",
    }

    base_payload: dict[str, Any] = {
        "patch_id": "p1",
        "base_graph_position": 1,
        "region_id": "region-1",
        "batch_id": "batch-1",
        "plan_source_node_id": "plan-1",
        "plan_verification_source_node_id": "verification-1",
        "semantic_schema_id": "schema.plan",
        "semantic_schema_version": 1,
        "objective": "Implement the change",
        "acceptance": ["tests pass"],
        "checks": [{"name": "tests"}],
        "rubric": ["complete"],
        "planning_horizon": 1,
    }
    await mcp.call_tool("create_effectful_batch", base_payload)
    await mcp.call_tool(
        "create_effectful_batch",
        {
            **base_payload,
            "batch_id": "batch-2",
            "worker_id": None,
            "verifier_id": None,
            "requirement_source_node_ids": ["requirement-1"],
            "accepted_plan_amendment_record_id": None,
            "rationale_record_id": None,
        },
    )

    assert calls == [
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_effectful_batch",
                    "args": {
                        "region_id": "region-1",
                        "batch_id": "batch-1",
                        "plan_source_node_id": "plan-1",
                        "plan_verification_source_node_id": "verification-1",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "objective": "Implement the change",
                        "acceptance": ["tests pass"],
                        "checks": [{"name": "tests"}],
                        "rubric": ["complete"],
                        "planning_horizon": 1,
                    },
                }
            ],
        },
        {
            "patch_id": "p1",
            "base_graph_position": 1,
            "macro_invocations": [
                {
                    "macro": "create_effectful_batch",
                    "args": {
                        "region_id": "region-1",
                        "batch_id": "batch-2",
                        "plan_source_node_id": "plan-1",
                        "plan_verification_source_node_id": "verification-1",
                        "semantic_schema_id": "schema.plan",
                        "semantic_schema_version": 1,
                        "objective": "Implement the change",
                        "acceptance": ["tests pass"],
                        "checks": [{"name": "tests"}],
                        "rubric": ["complete"],
                        "planning_horizon": 1,
                        "requirement_source_node_ids": ["requirement-1"],
                    },
                }
            ],
        },
    ]

    result = await mcp.call_tool("create_effectful_batch", base_payload)
    assert isinstance(result, tuple)
    assert result[1] == {"result": "accepted"}
    assert "accepted" in str(result[0][0])

    with pytest.raises(ToolError, match="Error executing tool create_effectful_batch"):
        await mcp.call_tool("create_effectful_batch", {**base_payload, "unexpected": True})

    restricted = build_graph_mcp_server(
        on_submit_graph_patch,
        None,
        allowed_tools=["submit_graph_patch"],
    )
    assert "create_effectful_batch" not in await _tool_names(restricted)


async def test_graph_grade_tool_calls_the_closure() -> None:
    calls: list[tuple[str, str, str | None]] = []

    async def on_submit_graph_patch(payload: dict[str, Any]) -> str:
        return "ok"

    async def on_grade(req_id: str, grade: str, grade_reason: str | None) -> None:
        calls.append((req_id, grade, grade_reason))

    mcp = build_graph_mcp_server(on_submit_graph_patch, on_grade)
    await mcp.call_tool("graph_grade", {"req_id": "R-01", "grade": "A", "grade_reason": "Good"})
    assert calls == [("R-01", "A", "Good")]


@pytest.mark.graph_qualification
@pytest.mark.parametrize("verifier", [False, True])
async def test_submission_contract_and_catalog_tools_share_canonical_adapter(
    verifier: bool,
) -> None:
    patches: list[dict[str, Any]] = []
    submissions: list[dict[str, Any]] = []
    grades: list[str] = []

    async def patch(payload: dict[str, Any]) -> str:
        patches.append(payload)
        return "accepted"

    async def submit(payload: dict[str, Any]) -> SubmissionAcknowledgement:
        submissions.append(payload)
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="accepted",
            execution_id="execution-1",
            graph_position=12,
        )

    async def grade(req_id: str, grade: str, grade_reason: str | None) -> None:
        grades.append(req_id)

    contract = SubmissionContract(
        outputs=(
            SubmissionOutputContract(
                port="artifact",
                schema_name="Artifact",
                semantic_schema_id="artifact",
                semantic_schema_version=1,
                semantic_role="implementation",
                content_json_schema={"type": "object"},
            ),
        )
    )
    server = build_graph_mcp_server(
        patch,
        grade if verifier else None,
        on_submit=submit,
        submission_contract=contract,
        allowed_tools=["submit_graph_patch"],
    )
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert tools["submit_graph_patch"].inputSchema == SUBMIT_GRAPH_PATCH_TOOL.input_schema()
    assert "submit" in tools
    assert ("graph_grade" in tools) == verifier
    envelope = {"patch_id": "p1", "base_graph_position": 1, "ops": []}
    await server.call_tool("submit_graph_patch", envelope)
    assert patches == [envelope]
    if verifier:
        await server.call_tool("graph_grade", {"req_id": "R-01", "grade": "pass"})
        assert grades == ["R-01"]
    raw_envelope = {"outputs": {"artifact": {}}, "unexpected": "preserved for ingress"}
    result = await server.call_tool("submit", raw_envelope)
    assert submissions == [raw_envelope]
    assert not isinstance(result, dict)
    first = result[0]
    assert first.type == "text"
    acknowledgement = SubmissionAcknowledgement.model_validate_json(first.text)
    assert acknowledgement.disposition == "durably_staged"
    assert acknowledgement.execution_id == "execution-1"
