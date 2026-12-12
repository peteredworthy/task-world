"""L5. Reading more evidence grants neither another answer type nor an edit."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from pydantic import ValidationError
import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource, RoutineConfig
from orchestrator.graph import (
    build_projection,
    node_payload_view,
    output_record_payloads_view,
    task_unit_escalation_brief_view,
    task_units_view,
)
from orchestrator.runners import ExecutionContext, ExecutionResult
from tests.integration.git_helpers import _git
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import (
    _DecisionScriptedAgent,
    _make_joined_harness,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(160)]


class EscalatingRunner(PresetRunner):
    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        if self._building_context and self._building_context.node_role == "escalation_planner":
            return _DecisionScriptedAgent(self.recover, self.execution_contexts)
        return super()._build_runner(*args, **kwargs)

    async def recover(self, context: ExecutionContext) -> dict[str, Any]:
        checkout = Path(context.working_dir)
        assert (checkout / "base.txt").read_text() == "draft-2\n"
        # An in-process collaborator is not subject to the Codex sandbox. Its
        # changes to the disposable checkout still cannot reach the next writer.
        (checkout / "unapproved.txt").write_text("escalation cannot publish this")
        return {
            "recovery_plan": {
                "action": "retry",
                "responsible_actor": "escalation_planner",
                "graph_changes": [],
                "reason": "FIX-BASE using the exact required line.",
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        if context.node_kind == "worker" and self.attempts < 2:
            self.attempts += 1
            (Path(context.working_dir) / "base.txt").write_text(f"draft-{self.attempts}\n")
            await submit()
            return ExecutionResult(success=True)
        if context.node_kind == "verifier" and self.attempts <= 2:
            for requirement in context.requirements:
                await grade(
                    requirement.partition(":")[0],
                    "F",
                    "draft incomplete " + "x" * 320 + f" END-{self.attempts}",
                )
            await submit()
            return ExecutionResult(success=True)
        assert not (Path(context.working_dir) / "unapproved.txt").exists()
        return await super().perform(context, submit, grade)


async def _run(root: Path, *, history: bool, renamed: bool) -> dict[str, Any]:
    root.mkdir()
    runner = EscalatingRunner()
    h = await _make_joined_harness(root, None, scenario="controls", factory_override=runner)
    try:
        source = yaml.safe_load((ROUTINES / "feature-delivery-fixed/routine.yaml").read_text())
        routine = source["routine"]
        graph = routine["graph"]
        graph["revision_budget"] = 2
        if history:
            graph["escalation_history"] = True
        if renamed:
            routine["id"] = "alternative-delivery"
            routine["name"] = "Another name"
            graph["work"][0]["objective"] = "Prepare the first artifact."
        programs = root / "programs"
        sha = install_program(programs, routine["id"], yaml.safe_dump(source))
        h.app.state.routine_dirs = [(programs, RoutineSource.LOCAL)]
        command = ProgramCommand(
            argv=[
                sys.executable,
                "-c",
                "from pathlib import Path; assert Path('base.txt').is_file()",
            ]
        )
        h.app.state.global_config.program_commands = {"base-check": command, "acceptance": command}
        body = dict(
            repo_name="project",
            branch="main",
            routine_id=routine["id"],
            agent_runner_type="codex_server",
            agent_runner_config={"model": "gpt-5.6-luna"},
        )
        grant = await h.client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": body},
        )
        assert grant.status_code == 201, grant.text
        created = await h.client.post(
            "/api/runs",
            json={**body, "reliable_plan_qualification_reference": grant.json()["reference"]},
        )
        assert created.status_code == 201, created.text
        assert created.json()["routine_sha"] == sha
        rid = created.json()["id"]
        path = f"/api/runs/{rid}"
        start = await h.client.post(path + "/start")
        assert start.status_code == 202, start.text
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        run = (await h.client.get(path)).json()
        events = await h.events(rid)
        assert run["status"] == "completed", (
            run["last_error"],
            outcome,
            [(c.node_kind, c.node_role) for c in runner.execution_contexts],
        )
        result = await h.client.get(path + "/graph/result")
        assert result.status_code == 200, result.text
        projection = build_projection(events)
        (context,) = [c for c in runner.execution_contexts if c.node_role == "escalation_planner"]
        assert context.node_id and context.submission_contract
        assert context.repository_read_only
        assert [o.port for o in context.submission_contract.outputs] == ["recovery_plan"]
        assert context.graph_patch_callback is None
        assert Path(context.working_dir) != Path(run["worktree_path"])
        assert not Path(context.working_dir).exists()
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Escalation packet:\n")[1])[0]
        response = await h.client.get(path + f"/graph/executions/{context.execution_id}/trace")
        assert response.status_code == 200, response.text
        trace = response.json()
        digest = "sha256:" + hashlib.sha256(context.prompt.encode()).hexdigest()
        assert trace["packet"]["content_hash"] == digest
        assert graph["work"][0]["objective"] in context.prompt
        records = output_record_payloads_view(projection)
        (plan,) = [
            r
            for r in records.values()
            if r.record_type == "recovery_plan" and r.producer_node_id == context.node_id
        ]
        if history:
            (prior,) = packet["prior_reviews"]
            replayed = task_unit_escalation_brief_view(projection, context.node_id)
            assert replayed and replayed["prior_reviews"] == [prior]
            report = records[prior["record_id"]]
            assert trace["bound_records"]["prior_reviews"] == [
                {"record_id": report.record_id, "prompt_disposition": "included"}
            ]
            assert prior["grades"] == [g.model_dump(mode="json") for g in report.value.grades]
            assert "END-1" in str(prior) and "END-2" not in str(prior)
        else:
            assert "prior_reviews" not in trace["bound_records"]
            assert "prior_reviews" not in packet and "END-1" not in context.prompt
        node = node_payload_view(projection, context.node_id)
        assert node and node["authority"]["allowed_actions"] == ["submit_records"]
        assert [r["mode"] for r in node["authority"]["resource_claims"]] == ["read"]
        worktree = Path(run["worktree_path"])
        assert not (worktree / "unapproved.txt").exists()
        assert _git(["show", "HEAD:base.txt"], worktree) == "base-ok"
        assert _git(["show", "HEAD:dependent.txt"], worktree) == "dependent-ok"
        assert not _git(["status", "--porcelain"], worktree)
        tree = _git(["rev-parse", "HEAD^{tree}"], worktree)
        print(rid, sha, tree, history, renamed, result.json()["outstanding_count"])
        return {
            "plan": plan.value.model_dump(),
            "schema": context.submission_contract.model_dump(),
            "authority": node["authority"],
            "tree": tree,
            "revisions": sorted(v.unit.revision for v in task_units_view(projection).values()),
            "obligations": [
                c.requirements for c in runner.execution_contexts if c.node_kind == "verifier"
            ],
            "outstanding": result.json()["outstanding_count"],
        }
    finally:
        await h.close()


async def test_escalation_reading_prior_reviews_keeps_reply_and_effects(tmp_path: Path) -> None:
    async with asyncio.TaskGroup() as group:
        extended = group.create_task(_run(tmp_path / "history", history=True, renamed=False))
        ordinary = group.create_task(_run(tmp_path / "ordinary", history=False, renamed=False))
        renamed = group.create_task(_run(tmp_path / "renamed", history=True, renamed=True))
    assert extended.result() == ordinary.result() == renamed.result()
    assert extended.result()["outstanding"] == 0
    assert extended.result()["revisions"] == [1, 3]


async def test_incompatible_second_receiver_cannot_create_a_run(tmp_path: Path) -> None:
    source = yaml.safe_load((ROUTINES / "read-inventory/routine.yaml").read_text())
    routine = source["routine"]
    inputs = routine["graph"]["nodes"]["summarize"]["inputs"]
    inputs["other"] = {"from": "read.data", "contract": "count"}
    with pytest.raises(ValidationError, match="incompatible receivers for read.data"):
        RoutineConfig.model_validate(routine)
    programs = tmp_path / "programs"
    install_program(programs, routine["id"], yaml.safe_dump(source))
    h = await _make_joined_harness(tmp_path, None, scenario="controls")
    try:
        h.app.state.routine_dirs = [(programs, RoutineSource.LOCAL)]
        created = await h.client.post(
            "/api/runs",
            json=dict(
                repo_name="project",
                branch="main",
                routine_id=routine["id"],
                agent_runner_type="codex_server",
            ),
        )
        assert created.status_code == 404 and created.json()["error"] == "routine_not_found"
        assert (await h.client.get("/api/runs")).json()["runs"] == []
        assert h.factory.execution_contexts == []
    finally:
        await h.close()
