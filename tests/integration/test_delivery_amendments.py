"""A rejected proposal may be repaired on the same question, never installed."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import node_states_view
from orchestrator.runners import SubmissionInvocation, SubmissionRejectedError
from tests.integration.git_helpers import _commit_file
from tests.integration.prepared_journeys import ProgramApp, ScriptedRunner
from tests.integration.test_backend_program import install_program
from tests.integration.test_graph_sequential_product_path import (
    _DecisionScriptedAgent,
    _make_joined_harness,
)
from tests.unit.delivery_stories import ALWAYS_PASS, before_plan, program_input, proposal
from tests.unit.graph_program_harness import routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(60)]


class _RepeatsFinishedWorkFirst(_DecisionScriptedAgent):
    """Sends the accepted work again under a new key, then the real answer."""

    refusals: list[Any]

    async def execute(
        self, context: Any, on_checklist_update: Any, on_submit: Any, **kwargs: Any
    ) -> Any:
        async def submit(invocation: SubmissionInvocation) -> Any:
            assert invocation.arguments
            answer = invocation.arguments["outputs"]["semantic_artifact"]
            done = program_input(context.prompt)["accepted"][0]["work"]
            repeated = {**answer, "work": {**done, "key": "again", "needs": ["base"]}}
            try:
                refused = await on_submit(
                    invocation.model_copy(
                        update={
                            "arguments": {"outputs": {"semantic_artifact": repeated}},
                            "answer_attempt_id": invocation.answer_attempt_id + "-invalid",
                            "transport_request_id": invocation.transport_request_id + "-invalid",
                        }
                    )
                )
            except SubmissionRejectedError as exc:
                refused = exc.acknowledgement
            self.refusals.append(refused)
            return await on_submit(invocation)

        return await super().execute(context, on_checklist_update, submit, **kwargs)


class _Planner(ScriptedRunner):
    def __init__(self, play: Any) -> None:
        super().__init__(play)
        self.refusals: list[Any] = []

    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        assert self._building_context is not None
        if self._building_context.node_role != "data_agent":
            return super()._build_runner(*args, **kwargs)
        agent = _RepeatsFinishedWorkFirst(self._answer, self.execution_contexts)
        agent.refusals = self.refusals
        return agent


async def test_a_refused_amendment_is_corrected_on_the_same_question(tmp_path: Path) -> None:
    building: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    questions: list[str] = []

    async def play(context: Any, _checkout: Path, _grade: Any) -> Any:
        if context.node_id == "program-plan-2":
            questions.append(context.prompt)
            answer = proposal(program_input(context.prompt), "dependent", finish=True)
            return {"semantic_artifact": answer}
        building.set_result(context.node_id)
        return await asyncio.Future()

    planner = _Planner(play)
    harness = await _make_joined_harness(
        tmp_path, None, scenario="proposals", factory_override=planner
    )
    try:
        routine = routine_source("feature-delivery")
        install_program(
            tmp_path / "programs", "feature-delivery", yaml.safe_dump({"routine": routine})
        )
        _commit_file(harness.repo, "SPEC.md", "Add two files.", "Goal")
        harness.app.state.routine_dirs = [(tmp_path / "programs", RoutineSource.LOCAL)]
        harness.app.state.global_config.program_commands = {
            name: ProgramCommand(argv=argv) for name, argv in ALWAYS_PASS.items()
        }
        app = ProgramApp(harness, routine, grant=True)
        await app.create()
        await app.adopt(before_plan("program-plan-2"))

        assert await app.reach(building) == "worker-delivery-dependent"

        (refused,) = planner.refusals
        assert refused.is_rejected and "repeated proposal" in refused.message
        assert len(questions) == 1
        events = await app.events()
        assert sum(event.event_type == "graph_patch_accepted" for event in events) == 2
        projection = await harness.controllers[-1].read_projection(app.run_id)
        assert not any("again" in node for node in node_states_view(projection))
    finally:
        await harness.close()
