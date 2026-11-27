"""Typed admission and normalization of operator-supplied per-batch checks."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


BatchCommandKey = Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")]
CommandLiteral = Annotated[str, Field(min_length=1)]


class RequiredBatchCommandPolicy(BaseModel):
    """Normalize a sealed compatibility alias without changing the submitted config."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    required_batch_commands: dict[BatchCommandKey, CommandLiteral] = Field(default_factory=dict)
    evaluation_batch_commands: dict[BatchCommandKey, CommandLiteral] = Field(default_factory=dict)

    @field_validator("required_batch_commands", "evaluation_batch_commands")
    @classmethod
    def commands_are_executable_literals(cls, commands: dict[str, str]) -> dict[str, str]:
        for key, command in commands.items():
            if not command.strip() or "\x00" in command:
                raise ValueError(f"batch {key!r} requires a non-whitespace command without NUL")
        return commands

    @model_validator(mode="after")
    def supplied_aliases_agree(self) -> "RequiredBatchCommandPolicy":
        if {"required_batch_commands", "evaluation_batch_commands"}.issubset(
            self.model_fields_set
        ) and self.required_batch_commands != self.evaluation_batch_commands:
            raise ValueError(
                "required_batch_commands and evaluation_batch_commands must agree when both are supplied"
            )
        return self

    @property
    def has_declared_commands(self) -> bool:
        return bool(self.model_fields_set)

    @property
    def normalized_commands(self) -> dict[str, str]:
        """Return an isolated value for the immutable routine snapshot to capture."""
        commands = (
            self.required_batch_commands
            if "required_batch_commands" in self.model_fields_set
            else self.evaluation_batch_commands
        )
        return dict(commands)


__all__ = ["RequiredBatchCommandPolicy"]
