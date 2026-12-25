"""The preset, authority and expansion are exercised via ordinary named creation."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
import json
import sys

import pytest

from orchestrator.graph import build_projection, program_result, task_units_view
from orchestrator.runners import ExecutionContext, ExecutionResult
from tests.integration.git_helpers import _git
from tests.integration.prepared_journeys import Grade, program_app
from tests.integration.test_graph_sequential_product_path import (
    _RecordingFactory,
    _ScriptedAgent,
    _DecisionScriptedAgent,
)
from tests.unit.delivery_stories import program_input, proposal, verdict
from tests.unit.graph_program_harness import routine_source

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


GOOD = b"#" * 5000 + b"\nquota = 1024\n"
BAD = b"#" * 5000 + b"\nquota = -1\n"
CHECK = (
    "from pathlib import Path; text = Path('quota.py').read_text(); "
    "assert '-' not in text, 'HTTP 413: the quota is negative'"
)


async def test_a_named_program_is_launched_repaired_audited_and_committed(tmp_path: Path) -> None:
    """The one journey through every production step. Its rules have their own unit tests."""
    prompts: dict[str, list[str]] = {}

    async def play(context: ExecutionContext, checkout: Path, grade: Grade) -> Any:
        node = context.node_id or ""
        prompts.setdefault(node, []).append(context.prompt)
        quota = checkout / "quota.py"
        if node == "worker-delivery-quota":
            quota.write_bytes(GOOD if quota.exists() else BAD)
            return None
        if node == "verifier-delivery-quota":
            # The reviewer is told the digest of the whole file, past any excerpt.
            assert hashlib.sha256(quota.read_bytes()).hexdigest() in context.prompt
            good = quota.read_bytes() == GOOD
            await grade("specification", "A" if good else "F", "Good" if good else "FIX-QUOTA")
            return None
        packet = program_input(context.prompt)
        if node == "program-inventory":
            assert packet["specification"] == "Set a nonnegative quota."
            answer: dict[str, Any] = {"observations": [p.name for p in checkout.glob("*.md")]}
        elif node == "program-plan-1":
            answer = proposal(packet, "quota", scope=["quota.py"], finish=True)
        else:
            assert node == "program-audit" and quota.read_bytes() == GOOD
            answer = verdict(packet)
        return {"semantic_artifact": answer}

    async with program_app(
        tmp_path,
        play,
        routine_source("feature-delivery"),
        {"acceptance": [sys.executable, "-B", "-c", CHECK]},
        specification="Set a nonnegative quota.",
    ) as app:
        # The operator already has the same bytes, uncommitted, in the project checkout.
        project = app.harness.repo
        (project / "quota.py").write_bytes(GOOD)
        await app.create()
        assert app.detail["routine_sha"] == _git(["rev-parse", "HEAD"], tmp_path / "programs")
        run = await app.finish()

        assert run["status"] == "completed", (run["last_error"], app.harness.outcomes)
        assert {node: len(seen) for node, seen in prompts.items()} == {
            "program-inventory": 1,
            "program-plan-1": 1,
            "worker-delivery-quota": 2,
            "verifier-delivery-quota": 2,
            "program-audit": 1,
        }
        assert "FIX-QUOTA" in prompts["worker-delivery-quota"][1]
        events = await app.events()
        projection = build_projection(events)
        (facts,) = task_units_view(projection).values()
        assert facts.unit.revision == 2
        failed, passed = [
            event.payload["value"]
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload["record_type"] == "check_result"
        ]
        assert (failed["status"], passed["status"]) == ("failed", "passed")
        assert "HTTP 413" in failed["stderr_tail"]

        result = await app.get("/graph/result")
        assert result == program_result(projection)
        assert (result["content"]["verdict"], result["outstanding_count"]) == ("passed", 0)
        commit = (await app.get("/branch-status"))["final_commit"]
        assert _git(["show", f"{commit}:quota.py"], project) == GOOD.decode().strip()
        worktree = Path(run["worktree_path"])
        assert _git(["rev-parse", "HEAD"], worktree) == commit
        assert not _git(["status", "--porcelain"], worktree)
        assert (project / "quota.py").read_bytes() == GOOD
        print(json.dumps({"id": app.run_id, "commit": commit, "coverage": result["content"]}))
