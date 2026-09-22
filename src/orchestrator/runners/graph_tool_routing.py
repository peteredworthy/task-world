"""Graph tool call routing and payload normalization.

Shared by every graph-capable runner adapter (codex_server, claude_cli).
All graph tools an LLM can call — ``submit_graph_patch`` plus the "macro"
tools that create/attach graph nodes and regions — normalize through the
same ``GraphPatchCallback`` (a single closure the graph dispatcher builds
per in-flight execution). This module owns that normalization so no
adapter has to duplicate it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

from orchestrator.config.enums import ChecklistStatus
from orchestrator.runners.graph_tool_catalog import (
    GRADE_TOOL,
    REQUEST_CLARIFICATION_TOOL,
    SUBMIT_TOOL,
)
from orchestrator.runners.types import (
    ChecklistUpdateCallback,
    ClarificationCallback,
    CompleteRecoveryCallback,
    GradeCallback,
    GraphPatchCallback,
    SubmitCallback,
    SubmissionAcknowledgement,
)
from orchestrator.runners.planner_tools import GRAPH_PLANNER_TOOL_ORDER

GRAPH_MACRO_TOOL_NAMES: frozenset[str] = frozenset(
    name for name in GRAPH_PLANNER_TOOL_ORDER if name != "submit_graph_patch"
)


class NormalizedPatchPayload(dict[str, Any]):
    """Canonical graph command payload retaining the native dynamic-tool shape.

    The mapping remains the canonical flat envelope consumed by graph commands.
    The side attribute is in-memory only and lets the dispatcher report nested
    ``patch.*`` paths without persisting wrapper input or rejected values.
    """

    def __init__(
        self,
        canonical: dict[str, Any],
        *,
        tool_input: dict[str, Any],
        nested: bool,
    ) -> None:
        super().__init__(canonical)
        self.tool_input = tool_input
        self.nested = nested


def is_allowed_tool(tool_name: str, allowlist: frozenset[str]) -> bool:
    return tool_name in allowlist


def enforce_tool_allowlist(tool_name: str, allowlist: frozenset[str]) -> None:
    if not is_allowed_tool(tool_name, allowlist):
        raise ValueError(f"Tool '{tool_name}' is not on the allow-list")


async def route_tool_call(
    tool_name: str,
    args: dict[str, Any],
    on_checklist_update: ChecklistUpdateCallback,
    on_submit: SubmitCallback,
    on_submit_graph_patch: GraphPatchCallback | None = None,
    on_grade: GradeCallback | None = None,
    on_complete_recovery: CompleteRecoveryCallback | None = None,
    on_request_clarification: ClarificationCallback | None = None,
    *,
    allowlist: frozenset[str],
    agent_label: str = "GraphRunner",
) -> str:
    """Route an allow-listed callback tool call to the appropriate callback.

    Tool routing:
    - ``update_checklist`` -> ``on_checklist_update(req_id, status, note)``
    - ``submit``           -> ``on_submit(args)`` for typed output submissions,
      retaining ``on_submit()`` for an empty ordinary submission
    - ``submit_graph_patch`` -> ``on_submit_graph_patch(payload)``
    - a name in ``GRAPH_MACRO_TOOL_NAMES`` -> ``on_submit_graph_patch(payload)``
      after macro-specific normalization
    - ``grade``            -> ``on_grade(req_id, grade, grade_reason)`` (verifier only)
    - ``request_clarification`` -> ``on_request_clarification(question)``
    - ``complete_recovery`` -> ``on_complete_recovery(outcome, notes)``

    Raises:
        ValueError: If ``tool_name`` is not on ``allowlist``.
    """
    enforce_tool_allowlist(tool_name, allowlist)

    if tool_name == "update_checklist":
        req_id: str = str(args.get("req_id", "")).strip()
        if not req_id:
            raise ValueError("update_checklist requires a non-empty 'req_id'")
        raw_status: str = str(args.get("status", "done"))
        note: str | None = args.get("note")
        status = ChecklistStatus(raw_status)
        await on_checklist_update(req_id, status, note)
        return ""

    if tool_name == SUBMIT_TOOL.name:
        if args:
            typed_submit = cast(
                Callable[[dict[str, Any] | None], Awaitable[SubmissionAcknowledgement | None]],
                on_submit,
            )
            acknowledgement = await typed_submit(dict(args))
        else:
            empty_submit = cast(
                Callable[[], Awaitable[SubmissionAcknowledgement | None]], on_submit
            )
            acknowledgement = await empty_submit()
        return acknowledgement.model_dump_json() if acknowledgement is not None else ""

    if tool_name == "submit_graph_patch":
        if on_submit_graph_patch is None:
            raise ValueError("submit_graph_patch is not registered for this session")
        payload = normalize_patch_payload(args)
        return await on_submit_graph_patch(payload)

    if tool_name in GRAPH_MACRO_TOOL_NAMES:
        if on_submit_graph_patch is None:
            raise ValueError(f"{tool_name} is not registered for this session")
        payload = normalize_macro_tool_payload(tool_name, args)
        return await on_submit_graph_patch(payload)

    if tool_name == GRADE_TOOL.name:
        if on_grade is None:
            raise ValueError("grade is not registered for this session")
        req_id = str(args.get("req_id", "")).strip()
        grade: str = str(args.get("grade", "")).strip()
        if not req_id:
            raise ValueError("grade requires a non-empty 'req_id'")
        if not grade:
            raise ValueError("grade requires a non-empty 'grade'")
        grade_reason: str | None = args.get("grade_reason")
        await on_grade(req_id, grade, grade_reason)
        return ""

    if tool_name == REQUEST_CLARIFICATION_TOOL.name:
        raw_question = args.get("question")
        question = raw_question.strip() if isinstance(raw_question, str) else ""
        if not question:
            raise ValueError("request_clarification requires a non-empty 'question'")
        if on_request_clarification is None:
            raise ValueError("request_clarification is not registered for this session")
        return await on_request_clarification(question)

    if tool_name == "complete_recovery":
        outcome: str = str(args.get("outcome", "retry"))
        notes: str | None = args.get("notes")
        if on_complete_recovery is None:
            raise ValueError("complete_recovery is not registered for this session")
        await on_complete_recovery(outcome, notes)
        return ""

    return ""


def normalize_macro_tool_payload(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    patch_id = args.get("patch_id")
    base_graph_position = args.get("base_graph_position")
    if not isinstance(patch_id, str) or not patch_id.strip():
        raise ValueError(f"{tool_name} requires a non-empty patch_id")
    if not isinstance(base_graph_position, int):
        raise ValueError(f"{tool_name} requires integer base_graph_position")

    macro_args = {
        key: value
        for key, value in args.items()
        if key not in {"patch_id", "base_graph_position", "rationale_record_id"}
    }
    payload: dict[str, Any] = {
        "patch_id": patch_id,
        "base_graph_position": base_graph_position,
        "macro_invocations": [{"macro": tool_name, "args": macro_args}],
    }
    rationale_record_id = args.get("rationale_record_id")
    if isinstance(rationale_record_id, str):
        payload["rationale_record_id"] = rationale_record_id
    return payload


def normalize_patch_payload(args: dict[str, Any]) -> dict[str, Any]:
    """Normalize a tool shape without discarding fields needed for diagnostics.

    Strict envelope validation is deliberately deferred to the graph dispatcher
    so malformed calls return a correlated, value-free diagnostic through the
    dynamic tool rather than raising here with only a generic routing error.
    """
    if "patch" in args:
        raw_patch = args.get("patch")
        payload = dict(cast(dict[str, Any], raw_patch)) if isinstance(raw_patch, dict) else {}
        for key, value in args.items():
            if key == "patch":
                if not isinstance(raw_patch, dict):
                    payload["patch"] = value
                continue
            # Preserve every unexpected wrapper field for strict command
            # validation.  Do not let it overwrite the nested envelope.
            payload[key if key not in payload else f"outer_{key}"] = value
    else:
        payload = dict(args)
    return NormalizedPatchPayload(
        payload,
        tool_input=dict(args),
        nested="patch" in args,
    )
