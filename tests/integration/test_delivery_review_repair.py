"""A negative product review must turn into a repair or an actionable stop."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from orchestrator.runners import ExecutionContext
from tests.integration.prepared_journeys import Grade, ProgramApp, program_app
from tests.unit.delivery_stories import (
    ALWAYS_PASS,
    GOAL,
    greeting_before_audit,
    program_input,
    verdict,
)
from tests.unit.graph_program_harness import routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(60)]

FINDING = "Missing uppercase.txt for hello."


async def _failed_audit(app: ProgramApp, coverage: str) -> dict[str, Any]:
    """The operator's trace of the audit, once it was refused."""
    (audit,) = [
        event.payload
        for event in await app.events()
        if event.event_type == "output_record_accepted"
        and event.payload["producer_node_id"] == "program-audit"
        and event.payload["record_type"] == "semantic_artifact"
    ]
    execution = audit["value"]["provenance"]["execution_id"]
    trace = await app.get(f"/graph/executions/{execution}/trace")
    assert trace["reason"] == FINDING
    assert any(finding["outcome"] == "passed" for finding in trace["findings"])
    (own,) = [f for f in trace["findings"] if f["record_id"] == audit["record_id"]]
    assert isinstance(own.pop("position"), int)
    assert own == {
        "record_id": audit["record_id"],
        "outcome": "failed",
        "reason": FINDING,
        "coverage": coverage,
    }
    return trace


async def test_a_failed_feature_audit_asks_the_planner_for_a_correction(tmp_path: Path) -> None:
    question: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    audited: list[dict[str, Any]] = []

    async def play(context: ExecutionContext, checkout: Path, _grade: Grade) -> Any:
        packet = program_input(context.prompt)
        if context.node_id == "program-audit":
            assert (checkout / "greeting.txt").read_text() == "hello\n"
            audited.append(packet)
            return {"semantic_artifact": verdict(packet, FINDING)}
        assert context.node_id == "program-plan-2"
        question.set_result(packet)
        return await asyncio.Future()

    async with program_app(
        tmp_path, play, routine_source("feature-delivery"), ALWAYS_PASS, specification=GOAL
    ) as app:
        await app.create()
        await app.adopt(greeting_before_audit())
        packet = await app.reach(question)

        coverage = audited[0]["coverage"]
        assert packet["failed_audit"]["reason"] == FINDING
        assert packet["failed_audit"]["coverage"] == coverage
        trace = await _failed_audit(app, coverage)
        (opened,) = [
            event
            for event in await app.events()
            if event.payload.get("operation_key") == packet["failed_audit"]["record_id"]
        ]
        assert trace["next_action"] == "replanning_opened"
        assert trace["next_position"] == opened.position


async def test_an_exhausted_feature_audit_exposes_the_finding_in_run_status(tmp_path: Path) -> None:
    audited: list[dict[str, Any]] = []

    async def play(context: ExecutionContext, _checkout: Path, _grade: Grade) -> Any:
        assert context.node_id == "program-audit"
        audited.append(program_input(context.prompt))
        return {"semantic_artifact": verdict(audited[-1], FINDING)}

    routine = routine_source("feature-delivery")
    routine["graph"]["max_decisions"] = 1
    async with program_app(tmp_path, play, routine, ALWAYS_PASS, specification=GOAL) as app:
        await app.create()
        await app.adopt(greeting_before_audit(max_decisions=1))
        await app.finish()
        await app.harness.consumer._process_run(app.run_id)
        run = await app.get("")

        assert run["status"] == "paused" and FINDING in run["last_error"]
        result = await app.harness.client.get(app.path + "/graph/result")
        assert result.status_code == 409 and FINDING in result.json()["detail"]
        assert (await app.get("/branch-status")).get("final_commit") is None
        trace = await _failed_audit(app, audited[0]["coverage"])
        assert trace["next_action"] == "unavailable" and trace["next_position"] is None
        assert len(audited) == 1
