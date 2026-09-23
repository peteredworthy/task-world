"""Builds a per-execution FastMCP tool server for a graph-dispatched node.

Each graph-dispatched claude_cli execution gets a fresh instance of this
server (see ``GraphDispatchExecutor._run_agent``), with every tool handler
closing directly over that execution's ``on_submit_graph_patch``/``on_grade``
callables — the same closures codex_server's in-process JSON-RPC session
already awaits directly today. All graph-patch tools funnel through the
shared ``graph_tool_routing.route_tool_call`` so the normalization logic
(macro-tool -> patch envelope) is identical to codex_server's.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, cast

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.lowlevel.server import request_ctx
from mcp.server.fastmcp.tools import Tool
from mcp.types import ContentBlock, TextContent, Tool as MCPTool
from pydantic import WithJsonSchema

from orchestrator.runners import (
    ATTACH_CHECK_TOOL,
    ATTACH_VERIFIER_TOOL,
    CONSTRUCT_RELIABLE_PLAN_REGION_TOOL,
    CREATE_CORRECTIVE_REGION_TOOL,
    CREATE_DISCOVERY_REGION_TOOL,
    CREATE_EFFECTFUL_BATCH_TOOL,
    CREATE_GAP_PLANNER_TOOL,
    CREATE_JOIN_TOOL,
    CREATE_PLAN_VERIFICATION_TOOL,
    CREATE_SUCCESSOR_PLANNER_TOOL,
    CREATE_WORK_REGION_TOOL,
    GRADE_TOOL,
    REQUEST_CLARIFICATION_TOOL,
    REQUEST_GATE_TOOL,
    RETIRE_OR_SUPERSEDE_TOOL,
    SUBMIT_TOOL,
    SUBMIT_GRAPH_PATCH_TOOL,
    ClarificationCallback,
    GraphToolSpec,
    GradeCallback,
    GraphPatchCallback,
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmitCallback,
    is_advisory_submission,
    is_decision_submission,
    route_graph_tool_call,
    submission_rejection_requires_stop,
    validate_reliable_plan_tool_specs,
)

_GRAPH_MCP_ALLOWLIST = frozenset(
    {
        "submit_graph_patch",
        "create_work_region",
        "create_corrective_region",
        "attach_verifier",
        "attach_check",
        "create_gap_planner",
        "create_join",
        "request_gate",
        "retire_or_supersede",
        "construct_reliable_plan_region",
        "create_discovery_region",
        "create_plan_verification",
        "create_successor_planner",
        "create_effectful_batch",
        GRADE_TOOL.aliases[0],
        REQUEST_CLARIFICATION_TOOL.name,
    }
)


async def _noop_checklist(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _noop_submit(*_args: Any, **_kwargs: Any) -> None:
    return None


class _SubmissionFastMCP(FastMCP):
    """FastMCP adapter that routes the raw submit envelope to canonical ingress."""

    def __init__(
        self,
        submission_contract: SubmissionContract,
        *,
        preserve_generated_schema: bool,
        name: str,
        instructions: str,
    ) -> None:
        self._submission_contract = submission_contract
        self._submission_input_schema = (
            None if preserve_generated_schema else SUBMIT_TOOL.input_schema(submission_contract)
        )
        self._submission_ingress: Callable[[dict[str, Any], str | None], Awaitable[str]] | None = (
            None
        )
        self._submission_closed_reason: str | None = None
        super().__init__(name=name, instructions=instructions)

    def bind_submission_ingress(
        self,
        ingress: Callable[[dict[str, Any], str | None], Awaitable[str]],
    ) -> None:
        self._submission_ingress = ingress

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        return [
            tool.model_copy(
                update={
                    "inputSchema": self._submission_input_schema,
                    # This adapter returns the acknowledgement as the first
                    # text block for wire compatibility; the base FastMCP
                    # function's inferred ``{"result": string}`` schema would
                    # otherwise reject that canonical MCP representation.
                    "outputSchema": None,
                }
            )
            if tool.name == "submit" and self._submission_input_schema is not None
            else tool
            for tool in tools
        ]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if name != "submit" or self._submission_ingress is None:
            return await super().call_tool(name, arguments)
        if self._submission_closed_reason is not None:
            raise ToolError(self._submission_closed_reason)
        try:
            try:
                request_id = str(request_ctx.get().request_id)
            except LookupError:
                request_id = None
            # Direct in-process calls have no MCP request envelope. The
            # payload-derived fallback remains deterministic for these tests
            # and local compatibility callers.
            rendered = await self._submission_ingress(arguments, request_id)
        except SubmissionRejectedError as exc:
            if submission_rejection_requires_stop(exc.acknowledgement):
                self._submission_closed_reason = str(exc)
            raise ToolError(str(exc)) from exc
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        # The connected graph-MCP client parses the first text block directly
        # as ``SubmissionAcknowledgement`` JSON. Bypass FastMCP's inferred
        # ``{"result": string}`` wrapper while retaining the advertised input
        # schema and routing the complete received arguments through ingress.
        return [TextContent(type="text", text=rendered)]


class _CatalogFastMCP(FastMCP):
    """FastMCP adapter that advertises schemas from the runner catalog."""

    def __init__(self, *, name: str, instructions: str) -> None:
        self._catalog_tools: dict[
            str, tuple[GraphToolSpec, Callable[[dict[str, Any]], Awaitable[str]]]
        ] = {}
        super().__init__(name=name, instructions=instructions)

    def register_catalog_tool(
        self,
        spec: GraphToolSpec,
        handler: Callable[[dict[str, Any]], Awaitable[str]],
    ) -> None:
        self._catalog_tools[spec.name] = (spec, handler)

        async def catalog_placeholder(**arguments: Any) -> str:
            del arguments
            return ""

        self.add_tool(catalog_placeholder, name=spec.name, description=spec.description)

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        return [
            tool.model_copy(
                update={"inputSchema": self._catalog_tools[tool.name][0].input_schema()}
            )
            if tool.name in self._catalog_tools
            else tool
            for tool in tools
        ]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        catalog_entry = self._catalog_tools.get(name)
        if catalog_entry is None:
            return await super().call_tool(name, arguments)
        spec, handler = catalog_entry
        try:
            spec.validate_transport_envelope(arguments)
            result = await handler(arguments)
        except (ToolError, ValueError) as exc:
            raise ToolError(f"Error executing tool {name}: {exc}") from exc
        return cast(Any, ([TextContent(type="text", text=result)], {"result": result}))


def build_graph_mcp_server(
    on_submit_graph_patch: GraphPatchCallback,
    on_grade: GradeCallback | None,
    *,
    allowed_tools: Sequence[str] | None = None,
    required_tools: Sequence[str] = (),
    on_submit: SubmitCallback | None = None,
    submission_contract: SubmissionContract | None = None,
    submission_invocation_factory: (Callable[[dict[str, Any]], SubmissionInvocation] | None) = None,
    on_request_clarification: ClarificationCallback | None = None,
) -> FastMCP:
    """Build a fresh MCP server exposing the graph tools for one execution.

    Args:
        on_submit_graph_patch: Closure the graph dispatcher built for this
            specific execution; every graph-patch tool call routes here
            after normalization.
        on_grade: The verifier-phase grade closure, or ``None`` for
            planner/builder executions (in which case ``graph_grade`` is
            not registered at all).
    """
    decision_submission = is_decision_submission(submission_contract)
    advisory_submission = is_advisory_submission(submission_contract)
    instructions = (
        "Decision answer tools for this single execution. Use submit once with "
        "the answer matching the supplied schema."
        if decision_submission
        else "Advisory submission tools for this single execution. Use submit once "
        "with the supplied recovery-plan schema."
        if advisory_submission
        else "Graph tools for this single execution. Use submit_graph_patch "
        "or one of the macro tools to propose graph mutations."
    )
    if submission_contract is not None:
        mcp: FastMCP = _SubmissionFastMCP(
            submission_contract,
            preserve_generated_schema=not (decision_submission or advisory_submission),
            name="orchestrator-graph-exec",
            instructions=instructions,
        )
    else:
        mcp = _CatalogFastMCP(name="orchestrator-graph-exec", instructions=instructions)
    enabled_tools: frozenset[str] = (
        frozenset(allowed_tools) if allowed_tools is not None else _GRAPH_MCP_ALLOWLIST
    )
    # ``required_tools`` is the existing dispatch carrier for a reliable-plan
    # assignment.  In that mode the controller's semantic constructor is the
    # sole graph mutation surface; exposing legacy macros would make the model
    # restate controller-owned topology and identities.  Gap planners retain
    # their corrective catalog because they do not carry this required-tool
    # preflight marker.
    if decision_submission or advisory_submission:
        enabled_tools = frozenset()
    elif required_tools:
        enabled_tools = enabled_tools & frozenset(required_tools)
    concrete_specs: list[dict[str, Any]] = []

    def _add_tool(function: Any, *, name: str, description: str) -> None:
        if name in enabled_tools or (
            name == GRADE_TOOL.aliases[0] and not decision_submission and not advisory_submission
        ):
            mcp.add_tool(function, name=name, description=description)
            concrete_specs.append(
                {
                    "name": name,
                    "inputSchema": Tool.from_function(
                        function, name=name, description=description
                    ).parameters,
                }
            )

    async def _route(tool_name: str, args: dict[str, Any]) -> str:
        return await route_graph_tool_call(
            tool_name,
            args,
            _noop_checklist,
            _noop_submit,
            on_submit_graph_patch=on_submit_graph_patch,
            on_grade=on_grade,
            on_request_clarification=on_request_clarification,
            allowlist=_GRAPH_MCP_ALLOWLIST | {GRADE_TOOL.name},
            agent_label="claude_cli-graph-exec",
        )

    if submission_contract is not None and submission_contract.requires_arguments:
        contract_summary = ", ".join(
            f"{output.port}: {output.schema_name} "
            f"{output.semantic_schema_id}@{output.semantic_schema_version}"
            for output in submission_contract.outputs
            if output.content_json_schema is not None
        )

        async def submit_raw(arguments: dict[str, Any], request_id: str | None) -> str:
            callback = on_submit or _noop_submit
            typed_callback = cast(
                Callable[
                    [dict[str, Any] | SubmissionInvocation | None],
                    Awaitable[SubmissionAcknowledgement | None],
                ],
                callback,
            )
            invocation: dict[str, Any] | SubmissionInvocation = arguments
            if submission_invocation_factory is not None:
                submission_invocation = submission_invocation_factory(arguments)
                if request_id is not None:
                    attempt_id = (
                        "answer-attempt-"
                        + hashlib.sha256(
                            "\x00".join(
                                (
                                    submission_invocation.execution_id,
                                    submission_invocation.transport_session_id,
                                    request_id,
                                )
                            ).encode("utf-8")
                        ).hexdigest()[:24]
                    )
                    submission_invocation = submission_invocation.model_copy(
                        update={
                            "transport_request_id": request_id,
                            "answer_attempt_id": attempt_id,
                        }
                    )
                invocation = submission_invocation
            acknowledgement = await typed_callback(invocation)
            return (
                acknowledgement.model_dump_json()
                if acknowledgement is not None
                else '{"disposition":"durably_staged","message":"submission is durably staged and pending runner completion; it is not yet accepted"}'
            )

        async def submit(outputs: dict[str, Any], context: Context[Any, Any, Any]) -> str:
            """Submit model-authored content keyed by the required output port."""
            return await submit_raw({"outputs": outputs}, context.request_id)

        input_schema = SUBMIT_TOOL.input_schema(submission_contract)
        outputs_schema = cast(
            dict[str, Any],
            cast(dict[str, Any], input_schema["properties"])["outputs"],
        )
        submit.__annotations__["outputs"] = Annotated[
            dict[str, Any], WithJsonSchema(outputs_schema)
        ]

        mcp.add_tool(
            submit,
            name="submit",
            description=(
                f"Return the required decision answer. Contract: {contract_summary}"
                if decision_submission
                else f"Submit required graph outputs. Contract: {contract_summary}"
            ),
        )
        if isinstance(mcp, _SubmissionFastMCP):
            mcp.bind_submission_ingress(submit_raw)

    async def route_submit_graph_patch(arguments: dict[str, Any]) -> str:
        return await _route(SUBMIT_GRAPH_PATCH_TOOL.name, arguments)

    if SUBMIT_GRAPH_PATCH_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(SUBMIT_GRAPH_PATCH_TOOL, route_submit_graph_patch)
        concrete_specs.append(SUBMIT_GRAPH_PATCH_TOOL.codex_spec())

    async def route_create_work_region(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_WORK_REGION_TOOL.name, arguments)

    if CREATE_WORK_REGION_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_WORK_REGION_TOOL, route_create_work_region)
        concrete_specs.append(CREATE_WORK_REGION_TOOL.codex_spec())

    async def route_create_corrective_region(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_CORRECTIVE_REGION_TOOL.name, arguments)

    if CREATE_CORRECTIVE_REGION_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_CORRECTIVE_REGION_TOOL, route_create_corrective_region)
        concrete_specs.append(CREATE_CORRECTIVE_REGION_TOOL.codex_spec())

    async def route_attach_verifier(arguments: dict[str, Any]) -> str:
        return await _route(ATTACH_VERIFIER_TOOL.name, arguments)

    if ATTACH_VERIFIER_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(ATTACH_VERIFIER_TOOL, route_attach_verifier)
        concrete_specs.append(ATTACH_VERIFIER_TOOL.codex_spec())

    async def route_attach_check(arguments: dict[str, Any]) -> str:
        return await _route(ATTACH_CHECK_TOOL.name, arguments)

    if ATTACH_CHECK_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(ATTACH_CHECK_TOOL, route_attach_check)
        concrete_specs.append(ATTACH_CHECK_TOOL.codex_spec())

    async def route_create_gap_planner(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_GAP_PLANNER_TOOL.name, arguments)

    if CREATE_GAP_PLANNER_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_GAP_PLANNER_TOOL, route_create_gap_planner)
        concrete_specs.append(CREATE_GAP_PLANNER_TOOL.codex_spec())

    async def route_create_join(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_JOIN_TOOL.name, arguments)

    if CREATE_JOIN_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_JOIN_TOOL, route_create_join)
        concrete_specs.append(CREATE_JOIN_TOOL.codex_spec())

    async def route_request_gate(arguments: dict[str, Any]) -> str:
        return await _route(REQUEST_GATE_TOOL.name, arguments)

    if REQUEST_GATE_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(REQUEST_GATE_TOOL, route_request_gate)
        concrete_specs.append(REQUEST_GATE_TOOL.codex_spec())

    async def route_retire_or_supersede(arguments: dict[str, Any]) -> str:
        return await _route(RETIRE_OR_SUPERSEDE_TOOL.name, arguments)

    if RETIRE_OR_SUPERSEDE_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(RETIRE_OR_SUPERSEDE_TOOL, route_retire_or_supersede)
        concrete_specs.append(RETIRE_OR_SUPERSEDE_TOOL.codex_spec())

    async def route_construct_reliable_plan_region(arguments: dict[str, Any]) -> str:
        return await _route(CONSTRUCT_RELIABLE_PLAN_REGION_TOOL.name, arguments)

    if CONSTRUCT_RELIABLE_PLAN_REGION_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(
            CONSTRUCT_RELIABLE_PLAN_REGION_TOOL,
            route_construct_reliable_plan_region,
        )
        concrete_specs.append(CONSTRUCT_RELIABLE_PLAN_REGION_TOOL.codex_spec())

    async def route_create_discovery_region(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_DISCOVERY_REGION_TOOL.name, arguments)

    if CREATE_DISCOVERY_REGION_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_DISCOVERY_REGION_TOOL, route_create_discovery_region)
        concrete_specs.append(CREATE_DISCOVERY_REGION_TOOL.codex_spec())

    async def route_create_plan_verification(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_PLAN_VERIFICATION_TOOL.name, arguments)

    if CREATE_PLAN_VERIFICATION_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(
            CREATE_PLAN_VERIFICATION_TOOL,
            route_create_plan_verification,
        )
        concrete_specs.append(CREATE_PLAN_VERIFICATION_TOOL.codex_spec())

    async def route_create_successor_planner(arguments: dict[str, Any]) -> str:
        return await _route(CREATE_SUCCESSOR_PLANNER_TOOL.name, arguments)

    if CREATE_SUCCESSOR_PLANNER_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_SUCCESSOR_PLANNER_TOOL, route_create_successor_planner)
        concrete_specs.append(CREATE_SUCCESSOR_PLANNER_TOOL.codex_spec())

    async def route_create_effectful_batch(arguments: dict[str, Any]) -> str:
        normalized_arguments = {key: value for key, value in arguments.items() if value is not None}
        return await _route(CREATE_EFFECTFUL_BATCH_TOOL.name, normalized_arguments)

    if CREATE_EFFECTFUL_BATCH_TOOL.name in enabled_tools:
        if not isinstance(mcp, _CatalogFastMCP):
            raise RuntimeError("catalog graph tools require the catalog FastMCP adapter")
        mcp.register_catalog_tool(CREATE_EFFECTFUL_BATCH_TOOL, route_create_effectful_batch)
        concrete_specs.append(CREATE_EFFECTFUL_BATCH_TOOL.codex_spec())

    if on_request_clarification is not None:

        async def request_clarification(question: str) -> str:
            """Pause this execution and ask the user one free-text question."""
            return await _route(
                REQUEST_CLARIFICATION_TOOL.name,
                {"question": question},
            )

        _add_tool(
            request_clarification,
            name=REQUEST_CLARIFICATION_TOOL.name,
            description="Pause this execution and ask the user one clarification question.",
        )

    if on_grade is not None:

        async def graph_grade(req_id: str, grade: str, grade_reason: str | None = None) -> str:
            """Set a grade on a requirement (verifier phase only)."""
            return await _route(
                GRADE_TOOL.name,
                {"req_id": req_id, "grade": grade, "grade_reason": grade_reason},
            )

        _add_tool(
            graph_grade,
            name=GRADE_TOOL.aliases[0],
            description=GRADE_TOOL.description,
        )

    if required_tools and not decision_submission:
        validate_reliable_plan_tool_specs(concrete_specs)
    return mcp
