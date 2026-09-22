"""Typed specifications for graph tools exposed by runner adapters.

The catalog owns transport-neutral tool identity and argument contracts. Each
adapter remains responsible for its own registration and result envelope; this
module supplies the shared graph argument schema and validation boundary.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast

from pydantic import BaseModel

from orchestrator.graph import (
    AttachCheckArgs,
    AttachVerifierArgs,
    ConstructReliablePlanRegionArgs,
    CreateCorrectiveRegionArgs,
    CreateDiscoveryRegionArgs,
    CreateEffectfulBatchArgs,
    CreateGapPlannerArgs,
    CreateJoinArgs,
    CreatePlanVerificationArgs,
    CreateSuccessorPlannerArgs,
    CreateWorkRegionArgs,
    RequestGateArgs,
    RetireOrSupersedeArgs,
    RecordSelector,
    SubmitGraphPatchArgs,
)
from orchestrator.runners.submission import (
    submission_tool_input_schema,
    validate_submission_arguments,
)
from orchestrator.runners.types import SubmissionContract


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _raw_patch_op_schema() -> dict[str, Any]:
    """Return the strict raw-op schema used by the Codex compatibility form."""

    string_or_null = _nullable({"type": "string"})
    object_or_null = _nullable({"type": "object"})
    string_array_or_null = _nullable({"type": "array", "items": {"type": "string"}})
    resource_claim = {
        "type": "object",
        "required": ["mode", "scope"],
        "properties": {
            "mode": {"type": "string"},
            "scope": {"type": "string"},
            "paths": _nullable({"type": "array", "items": {"type": "string"}}),
            "external_resource_key": string_or_null,
        },
        "additionalProperties": False,
        "allOf": [
            {
                "if": {"properties": {"mode": {"const": "external"}}, "required": ["mode"]},
                "then": {
                    "required": ["external_resource_key"],
                    "properties": {"external_resource_key": {"type": "string"}},
                },
            }
        ],
    }
    selector = RecordSelector.model_json_schema()
    selector["$id"] = "urn:orchestrator:record-selector"
    return {
        "type": "object",
        "required": ["op"],
        "properties": {
            "op": {
                "type": "string",
                "description": "Patch operation name; graph validation checks supported operations.",
            },
            "kind": string_or_null,
            "state": string_or_null,
            "edge_id": string_or_null,
            "node": object_or_null,
            "from_node_id": string_or_null,
            "from_node_kind": string_or_null,
            "from_node_role": string_or_null,
            "from_port": string_or_null,
            "to_node_id": string_or_null,
            "to_port": string_or_null,
            "required": _nullable({"type": "boolean"}),
            "dependency_type": _nullable({"enum": ["input_binding", "state_dependency"]}),
            "accepted_record_selector": _nullable(selector),
            "binding_policy": string_or_null,
            "prompt_hydration_policy": string_or_null,
            "freshness_policy": string_or_null,
            "purpose": string_or_null,
            "description": string_or_null,
            "selection": object_or_null,
            "metadata": object_or_null,
            "node_id": string_or_null,
            "resource_claims": _nullable({"type": "array", "items": resource_claim}),
            "allowed_actions": string_array_or_null,
            "task_region_id": string_or_null,
            "predecessor_node_ids": string_array_or_null,
            "failed_candidate_id": string_or_null,
            "worker_node": object_or_null,
            "verifier_node": object_or_null,
            "appealed_node_id": string_or_null,
            "appeal_type": string_or_null,
            "region_node_ids": string_array_or_null,
            "reason": string_or_null,
        },
        "additionalProperties": False,
    }


def _submit_patch_properties(raw_op_schema: dict[str, Any]) -> dict[str, Any]:
    ops = {
        "type": "array",
        "description": (
            "Strict low-level PatchOp values. Prefer macro tools; use raw ops only when no "
            "macro can express the mutation. The graph also applies operation-specific "
            "semantic validation."
        ),
        "items": raw_op_schema,
        "minItems": 0,
        "maxItems": 200,
    }
    macro_invocations = {
        "type": "array",
        "description": "Validated macros expanded and accepted in this same atomic patch.",
        "items": {
            "type": "object",
            "required": ["macro", "args"],
            "properties": {"macro": {"type": "string"}, "args": {"type": "object"}},
            "additionalProperties": False,
        },
        "maxItems": 20,
    }
    return {
        "patch_id": {"type": "string"},
        "base_graph_position": {"type": "integer", "minimum": -1},
        "ops": ops,
        "macro_invocations": macro_invocations,
        "rationale_record_id": {"type": "string"},
    }


def _submit_graph_patch_codex_schema() -> dict[str, Any]:
    properties = _submit_patch_properties(_raw_patch_op_schema())
    nested_properties = {
        **properties,
        "patch_id": properties["patch_id"],
        "base_graph_position": properties["base_graph_position"],
    }
    return {
        "type": "object",
        "properties": {
            "patch": {
                "type": "object",
                "required": ["patch_id", "base_graph_position"],
                "properties": nested_properties,
                "additionalProperties": False,
            },
            **properties,
        },
        "anyOf": [
            {"required": ["patch"]},
            {"required": ["patch_id", "base_graph_position", "ops"]},
            {"required": ["patch_id", "base_graph_position", "macro_invocations"]},
        ],
        "additionalProperties": False,
    }


def _submit_graph_patch_mcp_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "patch_id": {"title": "Patch Id", "type": "string"},
            "base_graph_position": {"title": "Base Graph Position", "type": "integer"},
            "ops": {"items": {"type": "object"}, "title": "Ops", "type": "array"},
            "macro_invocations": {
                "items": {"type": "object"},
                "title": "Macro Invocations",
                "type": "array",
            },
            "rationale_record_id": {"title": "Rationale Record Id", "type": "string"},
        },
        "required": ["patch_id", "base_graph_position"],
        "title": "submit_graph_patchArguments",
        "additionalProperties": False,
    }


def _wire_property_schema(
    schema: dict[str, Any], definitions: dict[str, Any], *, preserve_titles: bool = False
) -> dict[str, Any]:
    """Strip presentation metadata and inline local model references."""

    def wire(value: Any, *, preserve_titles: bool = False) -> Any:
        if isinstance(value, dict):
            mapping = cast(dict[str, Any], value)
            preserve_nested_titles = preserve_titles or bool(mapping.get("x-wire-preserve-titles"))
            if isinstance(mapping.get("$ref"), str):
                reference = cast(str, mapping["$ref"])
                definition_name = reference.removeprefix("#/$defs/")
                definition = definitions.get(definition_name)
                if isinstance(definition, dict):
                    mapping = {
                        **cast(dict[str, Any], definition),
                        **{key: item for key, item in mapping.items() if key != "$ref"},
                    }
            return {
                key: wire(item, preserve_titles=preserve_nested_titles)
                for key, item in mapping.items()
                if key not in {"default", "$ref", "x-wire-preserve-titles"}
                and (preserve_nested_titles or key != "title")
            }
        if isinstance(value, list):
            return [wire(item, preserve_titles=preserve_titles) for item in cast(list[Any], value)]
        return value

    wired = wire(deepcopy(schema))
    if not isinstance(wired, dict):
        raise TypeError("tool property schema must be an object")
    return cast(dict[str, Any], wired)


@dataclass(frozen=True, slots=True)
class GraphToolSpec:
    """Immutable transport-neutral specification for one graph tool."""

    name: str
    description: str
    argument_model: type[BaseModel]

    def input_schema(self) -> dict[str, Any]:
        """Return the complete flat wire schema for this graph tool."""

        model_schema = self.argument_model.model_json_schema(mode="validation")
        model_properties = model_schema.get("properties", {})
        model_required = model_schema.get("required", [])
        model_definitions = model_schema.get("$defs", {})
        if not isinstance(model_properties, dict) or not isinstance(model_required, list):
            raise TypeError(f"invalid argument schema for graph tool {self.name!r}")
        if not isinstance(model_definitions, dict):
            raise TypeError(f"invalid definitions for graph tool {self.name!r}")

        typed_properties = cast(dict[str, Any], model_properties)
        typed_required = cast(list[str], model_required)
        properties: dict[str, Any] = {
            "patch_id": {"type": "string"},
            "base_graph_position": {"type": "integer", "minimum": 0},
            "rationale_record_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        }
        for name, raw_property_schema in typed_properties.items():
            if isinstance(raw_property_schema, dict):
                properties[name] = _wire_property_schema(
                    cast(dict[str, Any], raw_property_schema),
                    cast(dict[str, Any], model_definitions),
                )

        return {
            "type": "object",
            "required": ["patch_id", "base_graph_position", *typed_required],
            "properties": properties,
            "additionalProperties": False,
        }

    def argument_names(self) -> tuple[str, ...]:
        """Return argument names in stable envelope-then-contract order."""

        return tuple(self.input_schema()["properties"])

    def required_argument_names(self) -> frozenset[str]:
        """Return the required names in the shared wire contract."""

        return frozenset(self.input_schema()["required"])

    def validate_arguments(self, arguments: dict[str, Any]) -> None:
        """Validate the complete flat tool envelope without rewriting values."""

        self.validate_transport_envelope(arguments)

        model_arguments = {
            key: value
            for key, value in arguments.items()
            if key not in {"patch_id", "base_graph_position", "rationale_record_id"}
        }
        self.argument_model.model_validate(model_arguments)

    def validate_transport_envelope(self, arguments: dict[str, Any]) -> None:
        """Validate wire shape while leaving macro semantics to the controller.

        Macro argument values must reach graph command validation so callers get
        the durable, path-aware rejection envelope.  Transport-only failures
        (unknown or omitted fields and malformed patch identity) still fail at
        the adapter boundary.
        """

        schema = self.input_schema()
        properties = schema["properties"]
        unknown = sorted(set(arguments) - set(properties))
        if unknown:
            raise ValueError(f"{self.name} received unexpected argument(s): {', '.join(unknown)}")

        missing = [name for name in schema["required"] if name not in arguments]
        if missing:
            raise ValueError(f"{self.name} requires: {', '.join(missing)}")

        patch_id = arguments["patch_id"]
        if not isinstance(patch_id, str) or not patch_id.strip():
            raise ValueError(f"{self.name} requires a non-empty patch_id")
        base_graph_position = arguments["base_graph_position"]
        if isinstance(base_graph_position, bool) or not isinstance(base_graph_position, int):
            raise ValueError(f"{self.name} requires integer base_graph_position")
        if base_graph_position < 0:
            raise ValueError(f"{self.name} requires non-negative base_graph_position")
        rationale_record_id = arguments.get("rationale_record_id")
        if rationale_record_id is not None and not isinstance(rationale_record_id, str):
            raise ValueError(f"{self.name} rationale_record_id must be a string or null")

    def codex_spec(self) -> dict[str, Any]:
        """Return the Codex dynamic-tool representation."""

        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema(),
        }


@dataclass(frozen=True, slots=True)
class SubmissionToolSpec:
    """Catalog adapter for the contract-driven ``submit`` tool.

    ``submission.py`` remains the owner of the canonical schema and validator.
    This small adapter gives transports the same catalog-facing identity as
    graph tools without moving or duplicating the dynamic output contract.
    """

    name: str
    description: str

    def input_schema(self, contract: SubmissionContract | None) -> dict[str, Any]:
        """Return the canonical submit schema for one selected contract."""

        return submission_tool_input_schema(contract)

    def validate_arguments(
        self,
        contract: SubmissionContract | None,
        arguments: dict[str, Any],
    ) -> None:
        """Validate submitted arguments through the canonical owner."""

        validate_submission_arguments(contract, arguments)

    def codex_spec(self, contract: SubmissionContract | None) -> dict[str, Any]:
        """Return the dynamic-tool representation used by Codex Server."""

        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema(contract),
        }


@dataclass(frozen=True, slots=True)
class GraphCallbackToolSpec:
    """Shared identity metadata for callbacks supported by both transports."""

    name: str
    description: str
    aliases: tuple[str, ...] = ()


SUBMIT_TOOL = SubmissionToolSpec(
    name="submit",
    description="Submit work for verification or complete the verification.",
)

GRADE_TOOL = GraphCallbackToolSpec(
    name="grade",
    description="Set a grade on a requirement (verifier phase only).",
    aliases=("graph_grade",),
)

REQUEST_CLARIFICATION_TOOL = GraphCallbackToolSpec(
    name="request_clarification",
    description="Request clarification on ambiguous requirements.",
)


class SubmitGraphPatchToolSpec(GraphToolSpec):
    """Catalog entry for the legacy-wrapped Codex and flat MCP patch forms."""

    def input_schema(self) -> dict[str, Any]:
        """Return FastMCP's intentionally narrower flat compatibility schema."""

        return _submit_graph_patch_mcp_schema()

    def validate_arguments(self, arguments: dict[str, Any]) -> None:
        """Validate flat arguments without rewriting omitted or null optionals."""

        schema = self.input_schema()
        unknown = sorted(set(arguments) - set(schema["properties"]))
        if unknown:
            raise ValueError(f"{self.name} received unexpected argument(s): {', '.join(unknown)}")
        missing = [name for name in schema["required"] if name not in arguments]
        if missing:
            raise ValueError(f"{self.name} requires: {', '.join(missing)}")
        self.argument_model.model_validate(arguments)

    def codex_spec(self) -> dict[str, Any]:
        """Return Codex's legacy nested-or-flat compatibility schema."""

        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": _submit_graph_patch_codex_schema(),
        }


CREATE_WORK_REGION_TOOL = GraphToolSpec(
    name="create_work_region",
    description="Create a work region in the graph.",
    argument_model=CreateWorkRegionArgs,
)

SUBMIT_GRAPH_PATCH_TOOL = SubmitGraphPatchToolSpec(
    name="submit_graph_patch",
    description=(
        "Submit a graph patch envelope. Prefer a graph macro tool whenever it expresses "
        "the mutation. Raw ops use the strict PatchOp schema shown here; unknown operation "
        "fields are rejected. Graph planners must use this tool or a macro to propose "
        "mutations or an explicit no-op decision."
    ),
    argument_model=SubmitGraphPatchArgs,
)

CREATE_CORRECTIVE_REGION_TOOL = GraphToolSpec(
    name="create_corrective_region",
    description="Create a corrective region in the graph.",
    argument_model=CreateCorrectiveRegionArgs,
)

ATTACH_VERIFIER_TOOL = GraphToolSpec(
    name="attach_verifier",
    description="Attach a verifier to the current graph region.",
    argument_model=AttachVerifierArgs,
)

ATTACH_CHECK_TOOL = GraphToolSpec(
    name="attach_check",
    description="Attach a check to the current graph region.",
    argument_model=AttachCheckArgs,
)

CREATE_GAP_PLANNER_TOOL = GraphToolSpec(
    name="create_gap_planner",
    description="Create a gap planner node for the graph.",
    argument_model=CreateGapPlannerArgs,
)

CREATE_JOIN_TOOL = GraphToolSpec(
    name="create_join",
    description="Create a join node in the graph.",
    argument_model=CreateJoinArgs,
)

REQUEST_GATE_TOOL = GraphToolSpec(
    name="request_gate",
    description="Request a human gate or authority decision for the current graph node.",
    argument_model=RequestGateArgs,
)

RETIRE_OR_SUPERSEDE_TOOL = GraphToolSpec(
    name="retire_or_supersede",
    description="Retire or supersede an existing graph node.",
    argument_model=RetireOrSupersedeArgs,
)

CONSTRUCT_RELIABLE_PLAN_REGION_TOOL = GraphToolSpec(
    name="construct_reliable_plan_region",
    description=(
        "Construct the complete reliable-plan region from substantive work decisions. "
        "The controller derives all graph identities, evidence wiring, snapshots, "
        "assignments, verification, final acceptance, and continuations."
    ),
    argument_model=ConstructReliablePlanRegionArgs,
)

CREATE_DISCOVERY_REGION_TOOL = GraphToolSpec(
    name="create_discovery_region",
    description="Create a read-only discovery region with a declared semantic output.",
    argument_model=CreateDiscoveryRegionArgs,
)

CREATE_EFFECTFUL_BATCH_TOOL = GraphToolSpec(
    name="create_effectful_batch",
    description="Create one declared implementation batch with checks and verification.",
    argument_model=CreateEffectfulBatchArgs,
)

CREATE_PLAN_VERIFICATION_TOOL = GraphToolSpec(
    name="create_plan_verification",
    description="Create independent verification for a declared semantic plan artifact.",
    argument_model=CreatePlanVerificationArgs,
)

CREATE_SUCCESSOR_PLANNER_TOOL = GraphToolSpec(
    name="create_successor_planner",
    description="Create one successor planning horizon from accepted semantic evidence.",
    argument_model=CreateSuccessorPlannerArgs,
)


__all__ = [
    "ATTACH_CHECK_TOOL",
    "ATTACH_VERIFIER_TOOL",
    "CONSTRUCT_RELIABLE_PLAN_REGION_TOOL",
    "CREATE_CORRECTIVE_REGION_TOOL",
    "CREATE_DISCOVERY_REGION_TOOL",
    "CREATE_EFFECTFUL_BATCH_TOOL",
    "CREATE_GAP_PLANNER_TOOL",
    "CREATE_JOIN_TOOL",
    "CREATE_PLAN_VERIFICATION_TOOL",
    "CREATE_SUCCESSOR_PLANNER_TOOL",
    "CREATE_WORK_REGION_TOOL",
    "GRADE_TOOL",
    "GraphCallbackToolSpec",
    "GraphToolSpec",
    "REQUEST_GATE_TOOL",
    "REQUEST_CLARIFICATION_TOOL",
    "RETIRE_OR_SUPERSEDE_TOOL",
    "SUBMIT_TOOL",
    "SUBMIT_GRAPH_PATCH_TOOL",
    "SubmissionToolSpec",
    "SubmitGraphPatchToolSpec",
]
