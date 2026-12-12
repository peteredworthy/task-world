"""Server-controlled source, invocation and version binding for named programs."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.db import AgentRunnerModelProfileDefaultModel
from orchestrator.runners import resolve_agent_binding, resolve_model_for_profile

from orchestrator.config import CodingProgram, GlobalConfig, RoutineConfig, program_digest
from orchestrator.git import resolve_branch_sha
from orchestrator.graph import program_parameters
from orchestrator.state import Run


class CodingGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: str
    interaction_contract: Literal["coding-v1"] = "coding-v1"
    launch_sha256: str
    source_sha: str


def launch_identity(run: Run) -> dict[str, Any]:
    return {
        "interaction_contract": "coding-v1",
        "source_sha": run.intended_seed_sha,
        "launch_sha256": program_digest(
            {
                "repo": run.repo_name,
                "branch": run.source_branch,
                "definition": run.routine_embedded,
                "routine_sha": run.routine_sha,
                "config": {k: v for k, v in run.config.items() if k != "_coding_grant"},
                "runner": run.agent_runner_type,
                "settings": run.agent_runner_config,
                "merge_strategy": run.merge_strategy,
            }
        ),
    }


async def program_assignments(
    session: AsyncSession, run: Run, routine: RoutineConfig
) -> dict[str, Any]:
    program = routine.graph
    runner = run.agent_runner_type
    if not program or not runner:
        raise ValueError("explicit agent runner required")
    if isinstance(program, CodingProgram):
        ids = {program.builder, program.reviewer}
        if not program.work:
            ids.add(program.planner)
    else:
        ids = {node.agent for node in program.nodes.values() if node.agent}
    defaults = await session.scalars(
        select(AgentRunnerModelProfileDefaultModel).where(
            AgentRunnerModelProfileDefaultModel.runner_type == runner.value
        )
    )
    mapping = {row.profile: row.model for row in defaults}
    assignments: dict[str, Any] = {}
    for agent_id in sorted(ids):
        binding = await resolve_agent_binding(session, agent_id)
        assignments[agent_id] = {
            "profile": binding.effective_profile.value,
            "prompt_digest": program_digest(binding.agent.system_prompt),
            "model": resolve_model_for_profile(
                binding.effective_profile, mapping, run.agent_runner_config.get("model")
            ),
        }
    return assignments


def require_executables(commands: dict[str, dict[str, Any]]) -> None:
    """Check actual command permissions at qualification, creation and start."""
    for name, command in commands.items():
        executable = Path(command["argv"][0])
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(f"unavailable executable for {name}")


def freeze_program(
    run: Run, routine: RoutineConfig, settings: GlobalConfig, supplied: dict[str, Any]
) -> None:
    program = routine.graph
    if program is None:
        raise ValueError("expected a program")
    params = program_parameters(program, supplied)
    commands = program.bind_commands(settings.program_commands)
    require_executables(commands)
    coding = isinstance(program, CodingProgram)
    run.config = {**supplied, **params, "task_units": coding, "_program_commands": commands}
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", run.repo_name):
        raise ValueError("invalid repository name")
    if (
        not run.source_branch
        or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", run.source_branch)
        or ".." in run.source_branch
    ):
        raise ValueError("invalid source branch")
    root = settings.paths.get_repos_path().resolve()
    repo = (root / run.repo_name).resolve()
    if repo.parent != root or not (repo / ".git").exists():
        raise ValueError("unknown target repository")
    run.intended_seed_sha = resolve_branch_sha(repo, "refs/heads/" + run.source_branch)
    if not run.intended_seed_sha:
        raise ValueError("unknown starting branch")
    if isinstance(program, CodingProgram) and not program.work:
        path = PurePosixPath(params["feature_spec_path"])
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or any(p.startswith(".") for p in path.parts)
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", str(path))
        ):
            raise ValueError("feature_spec_path: expected a repository-relative path")
        ref = run.intended_seed_sha + ":" + str(path)
        try:
            size = int(
                subprocess.check_output(
                    ["git", "cat-file", "-s", ref], cwd=repo, timeout=10, stderr=subprocess.DEVNULL
                )
            )
            if size < 1 or size > 16384:
                raise ValueError("feature_spec_path: specification must be 1..16384 bytes")
            spec = subprocess.check_output(
                ["git", "cat-file", "blob", ref], cwd=repo, timeout=10, stderr=subprocess.DEVNULL
            ).decode()
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise ValueError(
                "feature_spec_path: committed UTF-8 specification unavailable"
            ) from exc
        if not spec.strip():
            raise ValueError("feature_spec_path: empty specification")
        run.config["feature_spec_content"] = spec
