"""A negative product review must turn into a repair or an actionable stop."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import (
    SemanticArtifactRecord,
    build_projection,
    iter_final_invariant_blockers,
    output_record_payloads_view,
    program_result,
    task_units_view,
)
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _commit_file, _git
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


class GreetingRunner(PresetRunner):
    """Request an audit too early. Decide every verdict from the current checkout."""

    def __init__(self) -> None:
        super().__init__(grow=True)
        self.workers: list[dict[str, Any]] = []

    async def answer(self, context: Any) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        self.packets.append(packet)
        node = packet["node"]
        root = Path(context.working_dir)
        if node == "inventory":
            return {"semantic_artifact": {"observations": [p.name for p in root.glob("*.md")]}}
        evidence = list(packet["sources"])
        if node.startswith("audit"):
            greeting = (root / "greeting.txt").read_text()
            copy = root / "uppercase.txt"
            valid = greeting == "hello\n" and copy.exists() and copy.read_text() == greeting.upper()
            return {
                "semantic_artifact": {
                    "verdict": "passed" if valid else "failed",
                    "reason": "Both forms agree." if valid else "Missing uppercase.txt for hello.",
                    "coverage": packet["coverage"],
                    "evidence": evidence,
                }
            }
        finding = packet.get("failed_audit")
        key = "uppercase" if finding else "greeting"
        return {
            "semantic_artifact": {
                "work": {
                    "key": key,
                    "objective": "Write the uppercase copy." if finding else "Write hello.",
                    "scope": [key + ".txt"],
                    "covers": ["specification"],
                    "needs": [item["work"]["key"] for item in packet["accepted"][-1:]],
                },
                "because": finding["reason"] if finding else "Begin with the greeting.",
                "finish": True,
                "evidence": evidence,
            }
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        raw = context.prompt.split("Assigned work and mandatory evidence:\n", 1)[1]
        assigned = json.JSONDecoder().raw_decode(raw)[0]
        root = Path(context.working_dir)
        (name,) = assigned["work"]["scope"]
        expected = (
            "hello\n" if name == "greeting.txt" else (root / "greeting.txt").read_text().upper()
        )
        if context.node_kind == "worker":
            self.workers.append(assigned)
            (root / name).write_text(expected)
        else:
            valid = (root / name).read_text() == expected
            (criterion,) = assigned["minimum_grades"]
            await grade(criterion, "A" if valid else "F", f"Checked {name} against {expected!r}")
        await submit()
        return ExecutionResult(success=True)


async def test_failed_feature_audit_repairs_once_then_proves_new_tree(tmp_path: Path) -> None:
    await _review(tmp_path, exhausted=False)


async def test_exhausted_feature_audit_exposes_the_finding_in_run_status(tmp_path: Path) -> None:
    await _review(tmp_path, exhausted=True)


async def _review(tmp_path: Path, *, exhausted: bool) -> None:
    runner = GreetingRunner()
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        name = "feature-delivery"
        source = tmp_path / "programs"
        override = None
        if exhausted:
            data = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())
            data["routine"]["graph"]["max_decisions"] = 1
            override = yaml.safe_dump(data)
        sha = install_program(source, name, override)
        _commit_file(
            h.repo,
            "SPEC.md",
            "Write hello to greeting.txt and its uppercase form to uppercase.txt.",
            "Goal",
        )
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        check = (
            "from pathlib import Path; assert Path('greeting.txt').read_text().strip() == 'hello'"
        )
        h.app.state.global_config.program_commands = {
            "acceptance": ProgramCommand(argv=[sys.executable, "-c", check])
        }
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
        body["reliable_plan_qualification_reference"] = grant.raise_for_status().json()["reference"]
        created = (await h.client.post("/api/runs", json=body)).raise_for_status().json()
        assert created["routine_sha"] == sha
        rid = created["id"]
        path = f"/api/runs/{rid}"
        assert (await h.client.post(path + "/start")).status_code == 202
        await h.drain_start(rid)
        await h.wait_driver(rid)
        await h.consumer._process_run(rid)
        run = (await h.client.get(path)).raise_for_status().json()
        result = await h.client.get(path + "/graph/result")
        events = await h.events(rid)
        replayed = build_projection(events)
        artifacts = {
            r.producer_node_id: r
            for r in output_record_payloads_view(replayed).values()
            if isinstance(r, SemanticArtifactRecord)
        }
        failure = artifacts["program-audit"].value.content
        assert failure
        assert failure["verdict"] == "failed" and "uppercase.txt" in failure["reason"]
        audit = artifacts["program-audit"]
        execution = audit.value.provenance["execution_id"]
        trace = (
            (await h.client.get(path + f"/graph/executions/{execution}/trace"))
            .raise_for_status()
            .json()
        )
        assert trace["reason"] == failure["reason"]
        assert any(f["outcome"] == "passed" for f in trace["findings"])
        assert [f for f in trace["findings"] if f["record_id"] == audit.record_id] == [
            {
                "record_id": audit.record_id,
                "position": audit.graph_position,
                "outcome": "failed",
                "reason": failure["reason"],
                "coverage": failure["coverage"],
            }
        ]
        branch = (await h.client.get(path + "/branch-status")).raise_for_status().json()
        if exhausted:
            assert trace["next_action"] == "unavailable" and trace["next_position"] is None
            assert run["status"] == "paused"
            assert branch.get("final_commit") is None
            assert result.status_code == 409 and failure["reason"] in result.json()["detail"]
            assert failure["reason"] in run["last_error"]
            assert len(runner.workers) == 1 and "program-plan-2" not in artifacts
            with pytest.raises(ValueError, match="uppercase.txt"):
                program_result(replayed)
            return

        assert run["status"] == "completed", (run["last_error"], result.text)
        assert [p["node"] for p in runner.packets] == [
            "inventory",
            "plan-1",
            "audit",
            "plan-2",
            "audit-2",
        ]
        _, _, first, repair, final = runner.packets
        finding = repair["failed_audit"]
        (patch,) = [
            e
            for e in events
            if e.event_type == "graph_patch_accepted"
            and e.payload["operation_key"] == finding["record_id"]
        ]
        assert trace["next_action"] == "replanning_opened"
        assert trace["next_position"] == patch.position
        assert (
            finding["record_id"]
            == artifacts["program-audit"].record_id
            == repair["sources"]["failed_audit"]["record_id"]
        )
        assert finding["record_id"] in artifacts["program-plan-2"].value.source_record_ids
        assert finding["reason"] == failure["reason"]
        assert finding["coverage"] == failure["coverage"] == first["coverage"]
        assert runner.workers[1]["failed_audit"] == finding
        assert first["accepted"] == repair["accepted"] == final["accepted"][:1]
        assert sorted(u.unit.revision for u in task_units_view(replayed).values()) == [1, 1]
        assert len(runner.workers) == 2
        proof = result.raise_for_status().json()
        assert program_result(replayed) == proof
        assert proof["record_id"] == artifacts["program-audit-2"].record_id
        assert proof["content"]["verdict"] == "passed"
        assert proof["content"]["coverage"] == final["coverage"] != first["coverage"]
        commit = branch["final_commit"]
        assert _git(["show", commit + ":greeting.txt"], h.repo) == "hello"
        assert _git(["show", commit + ":uppercase.txt"], h.repo) == "HELLO"
        # Keep the verdict, aliases and digest. Replace only its actual source IDs
        # with those of the obsolete audit. Completion and readback must agree.
        stale = next(
            e
            for e in events
            if e.event_type == "output_record_accepted"
            and e.payload.get("record_id") == proof["record_id"]
        )
        value = {
            **stale.payload["value"],
            "source_record_ids": artifacts["program-audit"].value.source_record_ids,
        }
        replaced = stale.model_copy(update={"payload": {**stale.payload, "value": value}})
        damaged = build_projection([replaced if e is stale else e for e in events])
        assert any(
            b["kind"] == "program_obligation" for b in iter_final_invariant_blockers([], damaged)
        )
        with pytest.raises(ValueError, match="source"):
            program_result(damaged)
    finally:
        await h.close()
