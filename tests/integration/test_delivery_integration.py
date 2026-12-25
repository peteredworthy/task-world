"""A local pass is insufficient when a public cross-feature observation fails."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from orchestrator.runners import ExecutionContext
from tests.integration.prepared_journeys import Grade, program_app
from tests.unit.delivery_stories import QUOTA_COMMANDS, program_input, quota_delivery, verdict
from tests.unit.graph_program_harness import routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(60)]


async def test_the_cross_feature_command_observes_the_accepted_tree(tmp_path: Path) -> None:
    """The command and the parallel audit are both ready. Only the command can object."""
    question: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    async def play(context: ExecutionContext, _checkout: Path, _grade: Grade) -> Any:
        packet = program_input(context.prompt)
        if context.node_id == "program-audit-2":
            return {"semantic_artifact": verdict(packet)}
        assert context.node_id == "program-plan-3"
        question.set_result(packet)
        return await asyncio.Future()

    history = quota_delivery()
    routine = routine_source("feature-delivery")
    routine["graph"].update(integration_command="cross", parallel_audit=True)
    async with program_app(
        tmp_path, play, routine, QUOTA_COMMANDS, specification=history.specification
    ) as app:
        await app.create()
        await app.adopt(history)
        packet = await app.reach(question)

        assert packet["integration"] == {
            "passed": False,
            "reason": "trash bypasses quota",
            "observation": {"status": 413, "trash_entry_preserved": False},
        }
        (observation,) = [
            event.payload
            for event in await app.events()
            if event.event_type == "output_record_accepted"
            and event.payload["producer_node_id"] == "program-integration-2"
        ]
        assert packet["sources"]["integration"]["record_id"] == observation["record_id"]
        proof = observation["value"]["provenance"]
        # A negative observation is still a command that ran to a clean exit.
        assert (proof["source"], proof["exit_code"]) == ("data_command", 0)
        accepted = packet["accepted"][-1]["chain"][-1]
        assert (proof["snapshot_id"], proof["tree_sha"]) == (
            accepted["snapshot_id"],
            accepted["tree_sha"],
        )
