"""A task can pass before the product does. Its own missing test still needs repair."""

import json
from pathlib import Path
import sys
from typing import Any

import pytest

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.runners import ExecutionResult
from tests.integration.git_helpers import _commit_file, _git
from tests.integration.test_backend_program import install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(160)]

GOAL = "Set base.value to 42 and dependent.value to base.value + 1. Regression test both."


def _packet(prompt: str, label: str) -> Any:
    return json.JSONDecoder().raw_decode(prompt.split(label, 1)[1].lstrip())[0]


class _Reviewer(PresetRunner):
    def __init__(self) -> None:
        super().__init__(grow=True)
        self.reviews: list[tuple[str, str, list[str]]] = []

    async def answer(self, context: Any) -> dict[str, Any]:
        packet = _packet(context.prompt, "Program input:")
        self.packets.append(packet)
        root = Path(context.working_dir)
        missing = [name for name in ("base", "dependent") if not (root / f"{name}.py").exists()]
        if packet["node"] == "inventory":
            return {"semantic_artifact": {"observations": [f"Missing modules {missing}"]}}
        evidence = list(packet["sources"])
        if packet["node"] == "audit":
            assert packet["specification"] == GOAL
            complete = (
                not missing
                and (root / "base.py").read_text() == "value = 42\n"
                and "base.value + 1" in (root / "dependent.py").read_text()
                and (root / "test_base.py").is_file()
                and (root / "test_dependent.py").is_file()
            )
            return {
                "semantic_artifact": dict(
                    verdict="passed" if complete else "failed",
                    reason="Both values and both regression tests are present."
                    if complete
                    else "A module or regression test is missing or incorrect.",
                    evidence=evidence,
                    coverage=packet["coverage"],
                )
            }
        key = missing[0]
        return {
            "semantic_artifact": dict(
                because=f"The accepted tree lacks {key}.py.",
                evidence=evidence,
                finish=len(missing) == 1,
                work=dict(
                    key=key,
                    objective=f"Implement {key}.py with test_{key}.py.",
                    scope=[f"{key}.py", f"test_{key}.py"],
                    covers=["specification"],
                    needs=[w["work"]["key"] for w in packet["accepted"]],
                ),
            )
        }

    async def perform(self, context: Any, submit: Any, grade: Any) -> ExecutionResult:
        root = Path(context.working_dir)
        task = _packet(context.prompt, "Assigned work and mandatory evidence:")
        work = task["work"]
        key = work["key"]
        if context.node_kind == "worker":
            code = "value = 42\n" if key == "base" else "import base\nvalue = base.value + 1\n"
            (root / f"{key}.py").write_text(code)
            # The first builder omits the regression test. Discovery alone passes.
            if key == "dependent" or "Missing test_base.py" in context.prompt:
                (root / f"test_{key}.py").write_text(
                    f"import {key}, unittest\nclass Test(unittest.TestCase):\n"
                    f"    def test_value(self): self.assertEqual({key}.value, {42 if key == 'base' else 43})\n"
                )
        else:
            assert task["current_checks"]["acceptance"]["exit_code"] == 0
            (criterion,) = _packet(context.prompt, "Rubric:")
            # Honor the requirement actually issued, even if it asks for the whole product.
            if "full specification" in criterion["text"]:
                required = ["base.py", "test_base.py", "dependent.py", "test_dependent.py"]
            else:
                assert work["objective"] in criterion["text"]
                required = work["scope"]
            absent = [p for p in required if not (root / p).is_file()]
            self.reviews.append((key, criterion["text"], absent))
            await grade(
                criterion["id"],
                "F" if absent else "A",
                "Missing " + ", ".join(absent) if absent else "Files present and tests passed.",
            )
        await submit()
        return ExecutionResult(success=True)


async def test_local_review_repairs_missing_test_then_accepts_partial_feature(
    tmp_path: Path,
) -> None:
    runner = _Reviewer()
    h = await _make_joined_harness(tmp_path, None, scenario="coding", factory_override=runner)
    try:
        _commit_file(h.repo, "SPEC.md", GOAL, "Two modules")
        _commit_file(
            h.repo,
            "test_existing.py",
            "import unittest, pathlib\nclass Existing(unittest.TestCase):\n"
            "    def test_readme(self): self.assertTrue(pathlib.Path('README.md').is_file())\n",
            "Existing project check",
        )
        source = tmp_path / "programs"
        install_program(source, "feature-delivery")
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        h.app.state.global_config.program_commands = {
            "acceptance": ProgramCommand(argv=[sys.executable, "-B", "-m", "unittest", "discover"])
        }
        body = dict(
            repo_name="project",
            branch="main",
            routine_id="feature-delivery",
            agent_runner_type="codex_server",
            agent_runner_config={"model": "gpt-5.6-luna"},
        )
        grant = await h.client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": body},
        )
        body["reliable_plan_qualification_reference"] = grant.raise_for_status().json()["reference"]
        created = await h.client.post("/api/runs", json=body)
        rid = created.raise_for_status().json()["id"]
        path = "/api/runs/" + rid
        assert (await h.client.post(path + "/start")).status_code == 202
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        assert outcome.completed, (outcome.blocked_reason, runner.reviews)
        assert [(k, absent) for k, _, absent in runner.reviews] == [
            ("base", ["test_base.py"]),
            ("base", []),
            ("dependent", []),
        ]
        _, first, second, audit = runner.packets
        assert second["remaining"] == first["remaining"] == ["specification"]
        assert second["unassigned"] == []
        assert all(
            first["requirements"]["specification"] not in text for _, text, _ in runner.reviews
        )
        assert [w["work"]["key"] for w in second["accepted"]] == ["base"]
        result = (await h.client.get(path + "/graph/result")).raise_for_status().json()
        assert result["content"]["verdict"] == "passed"
        assert result["content"]["coverage"] == audit["coverage"]
        branch = (await h.client.get(path + "/branch-status")).raise_for_status().json()
        commit = branch["final_commit"]
        assert commit and _git(["show", f"{commit}:base.py"], h.repo) == "value = 42"
        assert "base.value + 1" in _git(["show", f"{commit}:dependent.py"], h.repo)
        for key in ("base", "dependent"):
            assert f"{key}.value" in _git(["show", f"{commit}:test_{key}.py"], h.repo)
    finally:
        await h.close()
