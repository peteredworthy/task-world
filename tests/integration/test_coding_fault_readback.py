"""Damaged check bindings survive a cold read as an actionable public refusal."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orchestrator.config import RoutineConfig
from orchestrator.graph import output_record_payloads_view
from tests.integration.prepared_journeys import program_app
from tests.unit.graph_program_harness import ProgramRun, Turn, routine_source

pytestmark = pytest.mark.graph_qualification

VERIFIER = "verifier-delivery-base"


def _add_base(turn: Turn) -> None:
    assert turn.node == "worker-delivery-base"
    turn.files["base.txt"] = b"base-ok\n"


async def test_substituted_check_pauses_before_review_and_names_missing_port_after_restart(
    tmp_path: Path,
) -> None:
    routine = routine_source("feature-delivery-fixed")
    graph = routine["graph"]
    graph["work"] = graph["work"][:1]
    graph["requirements"].pop("dependent")
    graph["work"][0]["checks"] = ["smoke", "acceptance"]
    commands = {key: ["/usr/bin/true", key] for key in ("smoke", "acceptance")}

    async def play(*_args: Any) -> None:
        raise AssertionError("no reviewer may start")

    async with program_app(tmp_path, play, routine, commands, specification="Add base.") as app:
        await app.create()
        seed = {path.name: path.read_bytes() for path in app.harness.repo.glob("*.md")}
        history = ProgramRun(
            RoutineConfig.model_validate(routine),
            commands,
            specification="Add base.",
            seed_files=seed,
        )
        history.start().drive(_add_base, before=VERIFIER)
        bindings = {
            event.payload["to_port"]: event
            for event in history.events
            if event.event_type == "input_bound" and event.payload["to_node_id"] == VERIFIER
        }
        first = bindings["check_result_0"].payload["record_ids"][0]
        second = bindings["check_result_1"]
        assert first != second.payload["record_ids"][0]
        position = output_record_payloads_view(history.state)[first].graph_position
        substituted = second.model_copy(
            update={
                "payload": {
                    **second.payload,
                    "record_ids": [first],
                    "record_bound_positions": {first: position},
                }
            }
        )
        damaged = [substituted if event is second else event for event in history.events]
        await app.adopt(replace(history, events=damaged))

        await app.finish()
        await app.harness.consumer._process_run(app.run_id)
        run = await app.get("")
        assert run["status"] == "paused", app.harness.outcomes
        assert "check_result_1" in run["last_error"]
        settled = await app.events()
        assert len(settled) > len(damaged)
        after = settled[len(damaged) :]
        assert not any(event.event_type == "runner_baseline_recorded" for event in after)
        refused = await app.harness.client.get(app.path + "/graph/result")
        assert refused.status_code == 409
        assert (await app.get(""))["last_error"] == run["last_error"]
        assert len(await app.events()) == len(settled)
