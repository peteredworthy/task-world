"""The preset, authority and expansion are exercised via ordinary named creation."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import sys

import pytest

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import (
    build_projection,
    task_units_view,
    output_record_payloads_view,
    node_kinds_view,
)
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _git, _commit_file
from tests.integration.test_backend_program import install_program
from tests.integration.test_graph_sequential_product_path import (
    _make_joined_harness,
    _RecordingFactory,
    _ScriptedAgent,
    _DecisionScriptedAgent,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(160)]


class PresetRunner(_RecordingFactory):
    def __init__(self, *, grow: bool = False):
        super().__init__()
        self.grow = grow
        self.attempts = 0
        self.packets = []

    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        if self._building_context.node_role == "data_agent":
            return _DecisionScriptedAgent(self.answer, self.execution_contexts)
        return _ScriptedAgent(self.perform, self.execution_contexts)

    async def answer(self, context: Any) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        self.packets.append(packet)
        if packet["node"] == "inventory":
            return {
                "semantic_artifact": {
                    "observations": ["The repository has no base or dependent file."]
                }
            }
        if packet["node"] == "audit":
            assert (Path(context.working_dir) / "dependent.txt").read_text() == "dependent-ok\n"
            assert (Path(context.working_dir) / "base.txt").read_text() == "base-ok\n"
            assert len(packet["accepted"]) == 2
            return {
                "semantic_artifact": {
                    "verdict": "passed",
                    "reason": "Both files verified on accepted tree.",
                    "coverage": packet["coverage"],
                    "evidence": list(packet["sources"]),
                }
            }
        assert self.grow
        assert "Preserve base-ok" in packet["specification"]
        second = bool(packet["accepted"])
        key = "dependent" if second else "base"
        if second:
            assert (Path(context.working_dir) / "base.txt").read_text() == "base-ok\n"
        return {
            "semantic_artifact": {
                "because": "The accepted base now supports the second file."
                if second
                else "Need a base first.",
                "evidence": list(packet["sources"]),
                "finish": second,
                "work": {
                    "key": key,
                    "objective": f"Add {key}.",
                    "scope": [key + ".txt"],
                    "covers": ["specification"],
                    "needs": ["base"] if second else [],
                },
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        checkout = Path(context.working_dir)
        base = checkout / "base.txt"
        if context.node_kind == "worker":
            self.attempts += 1
            if "dependent" in context.node_id:
                assert base.read_text() == "base-ok\n"
                (checkout / "dependent.txt").write_text("dependent-ok\n")
            elif self.attempts == 1:
                base.write_text("base-draft\n")
            else:
                assert "FIX-BASE" in context.prompt
                base.write_text("base-ok\n")
        else:
            passed = base.read_text() == "base-ok\n"
            for req in context.requirements:
                await grade(
                    req.partition(":")[0],
                    "A" if passed else "F",
                    "Correct" if passed else "FIX-BASE needs base-ok",
                )
        await submit()
        return ExecutionResult(success=True)


async def test_fixed_program_revises_and_audits_without_planning(tmp_path: Path) -> None:
    await _exercise(tmp_path, grow=False)


async def test_planner_extends_from_accepted_tree_and_preserves_prior_unit(tmp_path: Path) -> None:
    await _exercise(tmp_path, grow=True)


async def _exercise(tmp_path: Path, grow: bool) -> None:
    runner = PresetRunner(grow=grow)
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        name = "feature-delivery" if grow else "feature-delivery-fixed"
        source = tmp_path / "programs"
        sha = install_program(source, name)
        if grow:
            _commit_file(h.repo, "SPEC.md", "Preserve base-ok when adding dependent-ok.", "Goal")
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        check = "from pathlib import Path; assert Path('base.txt').read_text().strip() in ('base-ok','base-draft')"
        command = ProgramCommand(argv=[sys.executable, "-c", check])
        h.app.state.global_config.program_commands = {"base-check": command, "acceptance": command}
        body = dict(
            repo_name="project",
            branch="main",
            routine_id=name,
            agent_runner_type="codex_server",
            agent_runner_config={"model": "gpt-5.6-luna"},
        )
        ref = await h.client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": body},
        )
        assert ref.status_code == 201, ref.text
        body["reliable_plan_qualification_reference"] = ref.json()["reference"]
        assert (
            await h.client.post("/api/runs", json={**body, "merge_strategy": "merge"})
        ).status_code == 422
        for config in (
            {"acceptance_command_timeout_seconds": "180"},
            {"_program_commands": {}},
            {"acceptance_command_timeout_seconds": 120},
        ):
            bad = await h.client.post("/api/runs", json={**body, "config": config})
            assert bad.status_code == 422, bad.text
        assert (await h.client.get("/api/runs")).json()["runs"] == []
        created = await h.client.post("/api/runs", json=body)
        assert created.status_code == 201, created.text
        assert created.json()["routine_sha"] == sha
        assert (await h.client.post("/api/runs", json=body)).status_code == 409
        rid = created.json()["id"]
        path = f"/api/runs/{rid}"
        start = await h.client.post(path + "/start")
        assert start.status_code == 202, start.text
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        for e in events:
            if "rejected" in e.event_type or "recovery_requested" in e.event_type:
                print(
                    e.event_type,
                    str(e.payload.get("reason")),
                    str(e.payload.get("error_detail"))[:480],
                )
        assert run["status"] == "completed", (run["last_error"], outcome)
        projection = build_projection(events)
        assert sorted(v.unit.revision for v in task_units_view(projection).values()) == [1, 2]
        assert len(runner.packets) == (4 if grow else 1)
        assert runner.packets[-1]["node"] == "audit"
        facts = output_record_payloads_view(projection)
        assert sum(r.record_type == "check_result" for r in facts.values()) >= 3
        assert list(node_kinds_view(projection).values()).count("check") >= 2
        worktree = Path(run["worktree_path"])
        assert _git(["show", "HEAD:base.txt"], worktree) == "base-ok"
        assert _git(["show", "HEAD:dependent.txt"], worktree) == "dependent-ok"
        assert not _git(["status", "--porcelain"], worktree)
        print(
            json.dumps(
                {
                    "id": rid,
                    "commit": _git(["rev-parse", "HEAD"], worktree),
                    "tree": _git(["rev-parse", "HEAD^{tree}"], worktree),
                    "coverage": runner.packets[-1]["coverage"],
                }
            )
        )
    finally:
        await h.close()
