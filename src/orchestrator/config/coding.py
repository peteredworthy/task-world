"""Typed work declarations allowed by the first coding preset."""

from __future__ import annotations
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal, Self
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from orchestrator.config.program import Name, ProgramCommand, ProgramParameter


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


def validate_scope(values: list[str]) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError("duplicate scope")
    for value in values:
        path = PurePosixPath(value)
        if (
            not value
            or path.is_absolute()
            or str(path) != value
            or ".." in path.parts
            or "\\" in value
            or any(ord(c) < 32 for c in value)
            or any(part in {".git", ".orchestrator"} for part in path.parts)
        ):
            raise ValueError(f"invalid scope {value!r}")
    return values


class CodingWork(_Frozen):
    key: Name
    objective: str = Field(min_length=1, max_length=1800)
    scope: list[str] = Field(min_length=1, max_length=32)
    covers: list[Name] = Field(min_length=1, max_length=32)
    needs: list[Name] = Field(default_factory=list, max_length=1)
    checks: list[Name] = Field(default_factory=list, max_length=8)
    inspections: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=lambda: [], max_length=4
    )

    @field_validator("scope")
    @classmethod
    def paths(cls, values: list[str]) -> list[str]:
        return validate_scope(values)


class CodingProposal(_Frozen):
    because: str = Field(min_length=1, max_length=1800)
    evidence: list[str] = Field(min_length=1, max_length=64)
    work: CodingWork
    finish: bool


class CodingReview(_Frozen):
    verdict: Literal["passed", "failed"]
    reason: str = Field(min_length=1, max_length=4096)
    evidence: list[str] = Field(min_length=1, max_length=64)
    coverage: str = Field(pattern=r"^[a-f0-9]{64}$")


class FeatureRequirement(_Frozen):
    """A contribution can pass locally while this goal still needs whole-tree review."""

    review: Literal["feature"]
    description: str


class CodingProgram(_Frozen):
    version: int = Field(ge=1, le=1)
    preset: Literal["coding-v1"]
    scope: list[str] = Field(min_length=1, max_length=64)
    requirements: dict[Name, str | FeatureRequirement] = Field(min_length=1, max_length=32)
    expected: list[Name] = Field(default_factory=list, max_length=32)
    checks: list[Name] = Field(min_length=1, max_length=8)
    integration_command: Name | None = None
    parallel_audit: bool = False
    work: list[CodingWork] = Field(default_factory=lambda: [], max_length=16)
    revision_budget: int = Field(default=3, ge=1, le=10)
    escalation_history: bool = False
    max_decisions: int = Field(default=8, ge=1, le=16)
    builder: Name = "default-builder"
    reviewer: Name = "default-verifier"
    planner: Name = "default-planner"

    @property
    def requirement_text(self) -> dict[str, str]:
        return {
            key: value if isinstance(value, str) else value.description
            for key, value in self.requirements.items()
        }

    @property
    def feature_requirements(self) -> set[str]:
        return {k for k, v in self.requirements.items() if isinstance(v, FeatureRequirement)}

    def unassigned(self, work: list[CodingWork]) -> set[str]:
        return self.requirements.keys() - {key for item in work for key in item.covers}

    def local_requirement(self, name: str, work: CodingWork) -> str:
        value = self.requirements[name]
        if isinstance(value, str):
            return value
        return (
            f"Required contribution to {name} for this task only. {work.objective} "
            "The independent audit judges the full feature."
        )

    @staticmethod
    def predecessor(prior: list[CodingWork]) -> list[str]:
        return [prior[-1].key] if prior else []

    @property
    def parameters(self) -> dict[str, ProgramParameter]:
        result = {
            "acceptance_command_timeout_seconds": ProgramParameter(
                type="integer", default=180, minimum=1, maximum=3600
            )
        }
        if not self.work:
            result["feature_spec_path"] = ProgramParameter(type="string", default="SPEC.md")
        return result

    @model_validator(mode="after")
    def fixed(self) -> Self:
        validate_scope(self.scope)
        if (
            len(set(self.expected)) != len(self.expected)
            or set(self.expected) - self.requirements.keys()
        ):
            raise ValueError("expected duties must name distinct declared requirements")
        if self.parallel_audit and not self.integration_command:
            raise ValueError("a parallel audit requires a separate integration command")
        if self.integration_command and self.work:
            raise ValueError("corrective planning requires an open coding program")
        if any(not desc.strip() or len(desc) > 4096 for desc in self.requirement_text.values()):
            raise ValueError("empty or oversized requirement")
        if len(self.checks) != len(set(self.checks)):
            raise ValueError("duplicate check")
        prior: list[CodingWork] = []
        for work in self.work:
            self.validate_work(work, prior, finish=len(prior) + 1 == len(self.work))
            prior.append(work)
        return self

    def validate_work(self, work: CodingWork, prior: list[CodingWork], *, finish: bool) -> None:
        if work.needs != self.predecessor(prior):
            raise ValueError("writer must depend on the accepted predecessor alone")
        if len({q.strip().casefold() for q in work.inspections}) != len(work.inspections) or any(
            not q.strip() for q in work.inspections
        ):
            raise ValueError("inspections must ask distinct questions")

        def signature(item: CodingWork) -> tuple[str, set[str], set[str]]:
            return (" ".join(item.objective.split()).casefold(), set(item.scope), set(item.covers))

        if not work.objective.strip() or any(
            w.key == work.key or signature(w) == signature(work) for w in prior
        ):
            raise ValueError("repeated proposal: provide a new objective, scope or coverage")
        if not self.work and (
            work.checks
            or len(prior) >= self.max_decisions
            or (not finish and len(prior) + 1 == self.max_decisions)
        ):
            raise ValueError("proposal exceeds authority for commands or planning decisions")
        if any(
            p == "." or not any(s == "." or PurePosixPath(p).is_relative_to(s) for s in self.scope)
            for p in work.scope
        ):
            raise ValueError("work is outside permitted scope")
        if set(work.covers) - self.requirements.keys() or len(work.covers) != len(set(work.covers)):
            raise ValueError("unknown or repeated requirement")
        if len(work.checks) != len(set(work.checks)):
            raise ValueError("duplicate work check")
        if finish and self.unassigned([*prior, work]):
            raise ValueError("cannot finish with unassigned requirements")

    def bind_commands(self, approved: dict[str, ProgramCommand]) -> dict[str, dict[str, Any]]:
        bindings = set(self.checks).union(*(w.checks for w in self.work))
        if self.integration_command:
            bindings.add(self.integration_command)
        if missing := bindings - approved.keys():
            raise ValueError(f"missing approved checks {sorted(missing)}")
        if any(approved[name].environment for name in bindings):
            raise ValueError("coding checks require the standard isolated check environment")
        return {name: approved[name].model_dump(mode="json") for name in sorted(bindings)}
