"""Mandatory evidence that cannot be shown to an agent stops the run before it starts one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.runners import ExecutionResult
from tests.integration.prepared_journeys import program_app
from tests.integration.test_backend_program import install_program
from tests.integration.test_coding_program import PresetRunner
from tests.unit.delivery_stories import ALWAYS_PASS
from tests.unit.graph_program_harness import routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


async def launch(
    h: Any,
    root: Path,
    name: str,
    routine: dict[str, Any],
    commands: dict[str, ProgramCommand],
) -> str:
    source = root / "programs"
    sha = install_program(source, name, yaml.safe_dump(routine, sort_keys=False))
    h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
    h.app.state.global_config.program_commands = commands
    body = dict(
        repo_name="project",
        branch="main",
        routine_id=name,
        agent_runner_type="codex_server",
        agent_runner_config={"model": "gpt-5.6-luna"},
    )
    grant = await h.client.post(
        "/api/runs/reliable-plan-qualification",
        json={"interaction_contract": "coding-v1", "launch": body},
    )
    assert grant.status_code == 201, grant.text
    body["reliable_plan_qualification_reference"] = grant.json()["reference"]
    created = await h.client.post("/api/runs", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["routine_sha"] == sha
    rid = created.json()["id"]
    path = f"/api/runs/{rid}"
    assert (await h.client.post(path + "/start")).status_code == 202
    await h.drain_start(rid)
    await h.wait_driver(rid)
    return rid


class _Dependent(PresetRunner):
    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        checkout = Path(context.working_dir)
        if context.node_kind == "worker":
            if "dependent" in context.node_id:
                assert (checkout / "base.txt").read_text() == "base-ok\n"
                self.attempts += 1
                value = ("wrong", "almost", "dependent-ok")[self.attempts - 1]
                (checkout / "dependent.txt").write_text(value + "\n")
            else:
                (checkout / "base.txt").write_text("base-ok\n")
        else:
            for req in reversed(context.requirements):
                key = req.partition(":")[0]
                if key == "dependent" and self.attempts == 1:
                    await grade(key, "F", "REV-1 fails the dependent requirement")
                elif key == "style" and self.attempts in {1, 3}:
                    await grade(key, "B", "STYLE-PASSED the expected threshold")
                else:
                    await grade(key, "A", "Accepted")
        await submit()
        return ExecutionResult(success=True)


async def test_unrenderable_mandatory_program_input_spends_no_start(tmp_path: Path) -> None:
    async def play(*_args: Any) -> None:
        raise AssertionError("no agent may start")

    # 6,500 UTF-8 bytes, but 39,000 characters as a required JSON section.
    async with program_app(
        tmp_path,
        play,
        routine_source("feature-delivery"),
        ALWAYS_PASS,
        specification="\x7f" * 6500,
    ) as app:
        await app.create()
        run = await app.finish()
        assert not app.harness.factory.execution_contexts
        assert not any(
            event.payload.get("trigger") == "runtime_start_acknowledged"
            for event in await app.events()
        )
        assert "required program input" in str(run["last_error"])
