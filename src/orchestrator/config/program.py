"""Versioned, closed routine declarations. Executable bindings belong to the server."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from orchestrator.config.json_schema import json_schema_declaration_error

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class _Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ProgramCommand(_Declaration):
    version: int = Field(default=1, ge=1, le=1)
    argv: list[str] = Field(min_length=1, max_length=128)
    timeout_seconds: int = Field(default=60, ge=1, le=3600)
    max_output_bytes: int = Field(default=16384, ge=1, le=16384)
    environment: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def approved_executable(self) -> Self:
        if not self.argv[0].startswith("/") or any("\0" in arg for arg in self.argv):
            raise ValueError("program command requires a fixed absolute executable and argv")
        if any(not k.isidentifier() or "\0" in v for k, v in self.environment.items()):
            raise ValueError("invalid command environment")
        return self


class ProgramParameter(_Declaration):
    type: Literal["string", "boolean", "integer", "number"]
    default: str | int | bool | float | None = None
    minimum: int | None = None
    maximum: int | None = None

    def validate_value(self, value: object) -> None:
        allowed = {"string": (str,), "boolean": (bool,), "integer": (int,), "number": (int, float)}
        if type(value) not in allowed[self.type]:
            raise ValueError(f"expected {self.type}")
        if isinstance(value, (int, float)) and (
            (self.minimum is not None and value < self.minimum)
            or (self.maximum is not None and value > self.maximum)
        ):
            raise ValueError(f"outside allowed range {self.minimum}..{self.maximum}")

    @model_validator(mode="after")
    def valid_default(self) -> Self:
        if self.default is not None:
            self.validate_value(self.default)
        return self


def _reject_external_refs(value: object) -> None:
    if isinstance(value, dict):
        for key, element in cast(dict[str, Any], value).items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"}:
                raise ValueError("program contracts must be self-contained without references")
            _reject_external_refs(element)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            _reject_external_refs(item)


class ProgramContract(_Declaration):
    meaning: str = Field(min_length=1, max_length=4096)
    json_schema: dict[str, Any] = Field(alias="schema")

    @model_validator(mode="after")
    def closed_object(self) -> Self:
        _reject_external_refs(self.json_schema)
        error = json_schema_declaration_error(self.json_schema)
        if (
            error
            or self.json_schema.get("type") != "object"
            or self.json_schema.get("additionalProperties") is not False
        ):
            raise ValueError(error or "receiver requires a closed object schema")
        return self

    def digest(self) -> str:
        return program_digest(self.model_dump(mode="json", by_alias=True))


def program_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


class ProgramPort(_Declaration):
    source: str = Field(alias="from", pattern=r"^[a-z][a-z0-9_-]{0,63}\.[a-z][a-z0-9_-]{0,63}$")
    contract: Name


class ProgramCondition(_Declaration):
    port: Name
    nonempty: Name


class ProgramNode(_Declaration):
    kind: Literal["agent", "command"]
    agent: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    binding: Name | None = None
    when: ProgramCondition | None = None
    inputs: dict[Name, ProgramPort] = Field(default_factory=dict)
    output: Name
    objective: str = Field(default="", max_length=4096)

    @model_validator(mode="after")
    def handler(self) -> Self:
        if (self.kind == "agent") != (self.agent is not None) or (self.kind == "command") != (
            self.binding is not None
        ):
            raise ValueError("provide exactly the handler for this node kind")
        if self.when and (self.kind != "command" or self.when.port not in self.inputs):
            raise ValueError("a command condition must select a bound port")
        return self


class RoutineProgram(_Declaration):
    version: int = Field(ge=1, le=1)
    parameters: dict[Name, ProgramParameter] = Field(default_factory=dict)
    contracts: dict[Name, ProgramContract] = Field(min_length=1)
    nodes: dict[Name, ProgramNode] = Field(min_length=1, max_length=128)
    result: ProgramPort

    @field_validator("parameters")
    @classmethod
    def public_names(cls, value: dict[str, ProgramParameter]) -> dict[str, ProgramParameter]:
        if any(
            name.startswith("reliable_plan_")
            or name
            in {"graph_execution_budget", "task_units", "feature_spec_content", "feature_spec_path"}
            for name in value
        ):
            raise ValueError("reserved launch parameter")
        return value

    def receivers(self) -> dict[str, str]:
        selected: dict[str, str] = {}
        active: set[str] = set()

        def visit(port: ProgramPort) -> None:
            key, output = port.source.split(".")
            if key in active:
                raise ValueError(f"cycle at {port.source}")
            if key not in self.nodes or self.nodes[key].output != output:
                raise ValueError(f"unknown output {port.source}")
            if port.contract not in self.contracts:
                raise ValueError(f"unknown contract {port.contract}")
            if key in selected:
                if selected[key] != port.contract:
                    raise ValueError(f"incompatible receivers for {port.source}")
                return
            active.add(key)
            node = self.nodes[key]
            for upstream in node.inputs.values():
                visit(upstream)
            if node.when:
                original = node.inputs[node.when.port]
                props = self.contracts[original.contract].json_schema.get("properties", {})
                if (
                    original.contract != port.contract
                    or props.get(node.when.nonempty, {}).get("type") != "array"
                ):
                    raise ValueError(
                        "conditional pass-through requires an array and identical contract"
                    )
            active.remove(key)
            selected[key] = port.contract

        visit(self.result)
        if set(self.nodes) != set(selected):
            raise ValueError("every operation must contribute to the declared result")
        return selected

    @model_validator(mode="after")
    def topology(self) -> Self:
        self.receivers()
        return self

    def bind_commands(self, approved: dict[str, ProgramCommand]) -> dict[str, dict[str, Any]]:
        bindings: dict[str, dict[str, Any]] = {}
        for node in self.nodes.values():
            if node.binding:
                if node.binding not in approved:
                    raise ValueError(f"missing approved command {node.binding}")
                bindings[node.binding] = approved[node.binding].model_dump(mode="json")
        return bindings
