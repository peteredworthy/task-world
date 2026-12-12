"""A rejected proposal may be repaired on the same question, never installed."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import sys

import pytest

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import build_projection, task_units_view, program_result
from orchestrator.runners import SubmissionInvocation, SubmissionRejectedError
from tests.integration.git_helpers import _commit_file
from tests.integration.test_backend_program import install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_sequential_product_path import (
    _make_joined_harness,
    _DecisionScriptedAgent,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


class RepairProposal(_DecisionScriptedAgent):
    def __init__(self, runner: Planner) -> None:
        super().__init__(runner.answer, runner.execution_contexts)
        self.runner = runner

    async def execute(
        self, context: Any, on_checklist_update: Any, on_submit: Any, **kwargs: Any
    ) -> Any:
        async def submit(invocation: SubmissionInvocation) -> Any:
            packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[
                0
            ]
            assert invocation.arguments
            good = invocation.arguments["outputs"]["semantic_artifact"]
            bad = {**good, "work": dict(good["work"])}
            if not packet["accepted"]:
                bad["evidence"] = ["unobserved"]
                expected = "cite each exact source"
            else:
                assert packet["accepted"][0]["work"]["key"] == "base"
                assert packet["accepted"][0]["checks"]["acceptance"]["exit_code"] == 0
                bad["work"] = {**packet["accepted"][0]["work"], "key": "again", "needs": ["base"]}
                expected = "repeated proposal"
            try:
                rejected = await on_submit(
                    invocation.model_copy(
                        update={
                            "arguments": {"outputs": {"semantic_artifact": bad}},
                            "answer_attempt_id": invocation.answer_attempt_id + "-invalid",
                            "transport_request_id": invocation.transport_request_id + "-invalid",
                        }
                    )
                )
            except SubmissionRejectedError as exc:
                rejected = exc.acknowledgement
            self.runner.failures.append((packet["node"], rejected.disposition, rejected.message))
            assert rejected.is_rejected and expected in rejected.message
            return await on_submit(invocation)

        return await super().execute(context, on_checklist_update, submit, **kwargs)


class Planner(PresetRunner):
    def __init__(self) -> None:
        super().__init__(grow=True)
        self.failures: list[tuple[str, str, str]] = []

    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        if self._building_context.node_id.startswith("program-plan-"):
            return RepairProposal(self)
        return super()._build_runner(*args, **kwargs)


async def test_reject_initial_and_repeated_amendment_without_changing_the_accepted_prefix(
    tmp_path: Path,
) -> None:
    runner = Planner()
    h = await _make_joined_harness(tmp_path, None, scenario="proposals", factory_override=runner)
    try:
        _commit_file(h.repo, "SPEC.md", "Preserve base-ok when adding dependent-ok.", "Goal")
        source = tmp_path / "programs"
        install_program(source, "feature-delivery")
        h.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        h.app.state.global_config.program_commands = {
            "acceptance": ProgramCommand(argv=[sys.executable, "-V"])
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
        assert grant.status_code == 201, grant.text
        body["reliable_plan_qualification_reference"] = grant.json()["reference"]
        created = await h.client.post("/api/runs", json=body)
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        path = "/api/runs/" + rid
        assert (await h.client.post(path + "/start")).status_code == 202
        await h.drain_start(rid)
        outcome = await h.wait_driver(rid)
        events = await h.events(rid)
        print(rid, runner.failures, [e.event_type for e in events if "reject" in e.event_type])
        assert [a[:2] for a in runner.failures] == [
            ("plan-1", "rejected"),
            ("plan-2", "rejected"),
        ], runner.failures
        assert (await h.client.get(path)).json()["status"] == "completed", outcome
        assert sum(e.event_type == "graph_patch_accepted" for e in events) == 2
        assert not any(
            e.event_type == "node_created" and "again" in e.payload["node_id"] for e in events
        )
        projection = build_projection(events)
        assert sorted(t.unit.revision for t in task_units_view(projection).values()) == [1, 2]
        assert program_result(projection)["outstanding_count"] == 0
    finally:
        await h.close()
