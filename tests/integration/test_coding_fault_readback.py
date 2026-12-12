"""Damaged check bindings survive a cold read as an actionable public refusal."""

from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

from orchestrator.config import ProgramCommand, RunStatus
from orchestrator.db import RunRepository
from orchestrator.graph import build_projection, output_record_payloads_view
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import seed_default_agents
from tests.integration.test_backend_program import ROUTINES
from tests.integration.test_coding_evidence import _Dependent, launch
from tests.integration.test_graph_sequential_product_path import _make_joined_harness
from tests.run_metadata_fixtures import persist_run_fixture

pytestmark = [pytest.mark.graph_qualification, pytest.mark.slow, pytest.mark.timeout(180)]


class _OneFile(_Dependent):
    async def answer(self, context: Any) -> dict[str, Any]:
        import json

        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        assert (
            packet["node"] == "audit"
            and (Path(context.working_dir) / "base.txt").read_text() == "base-ok\n"
        )
        return {
            "semantic_artifact": {
                "verdict": "passed",
                "reason": "Base verified.",
                "coverage": packet["coverage"],
                "evidence": list(packet["sources"]),
            }
        }


async def test_substituted_check_pauses_before_review_and_names_missing_port_after_restart(
    tmp_path: Path,
) -> None:
    name = "feature-delivery-fixed"
    routine = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())
    graph = routine["routine"]["graph"]
    graph["work"] = graph["work"][:1]
    graph["requirements"].pop("dependent")
    graph["work"][0]["checks"] = ["smoke", "acceptance"]
    commands = {
        key: ProgramCommand(
            argv=[
                sys.executable,
                "-c",
                "from pathlib import Path; assert Path('base.txt').is_file()",
                key,
            ]
        )
        for key in graph["work"][0]["checks"]
    }
    original = tmp_path / "original"
    original.mkdir()
    h = await _make_joined_harness(original, None, scenario="original", factory_override=_OneFile())
    try:
        rid = await launch(h, original, name, routine, commands)
        path = f"/api/runs/{rid}"
        assert (await h.client.get(path)).json()["status"] == "completed"
        events = await h.events(rid)
        async with h.app.state.session_factory() as session:
            run = await RunRepository(session).get(rid)
    finally:
        await h.close()

    verifier = "verifier-delivery-base"
    cutoff = next(
        i
        for i, e in enumerate(events)
        if e.event_type == "lease_granted" and e.payload["node_id"] == verifier
    )
    prefix = events[:cutoff]
    bindings = {
        e.payload["to_port"]: e
        for e in prefix
        if e.event_type == "input_bound" and e.payload["to_node_id"] == verifier
    }
    first = bindings["check_result_0"].payload["record_ids"][0]
    second = bindings["check_result_1"]
    assert first != second.payload["record_ids"][0]
    records = output_record_payloads_view(build_projection(prefix))
    substituted = second.model_copy(
        update={
            "payload": {
                **second.payload,
                "record_ids": [first],
                "record_bound_positions": {first: records[first].graph_position},
            }
        }
    )
    damaged = [substituted if e is second else e for e in prefix]
    cold = tmp_path / "replay"
    cold.mkdir()
    factory = _OneFile()
    replay = await _make_joined_harness(cold, None, scenario="replay", factory_override=factory)
    try:
        run.status = RunStatus.ACTIVE
        run.completed_at = None
        async with replay.app.state.session_factory() as session:
            await seed_default_agents(session)
            await persist_run_fixture(session, run)
            await GraphEventStore(session).append_events(rid, 0, damaged)
            await session.commit()
        outcome = await replay.driver.run(rid)
        await replay.consumer._process_run(rid)
        current = (await replay.client.get(path)).raise_for_status().json()
        print(rid, outcome, current["status"], current["last_error"])
        assert current["status"] == "paused"
        assert "check_result_1" in current["last_error"]
        assert not factory.execution_contexts
        settled = await replay.events(rid)
        assert len(settled) > cutoff
        assert not any(e.event_type == "runner_baseline_recorded" for e in settled[cutoff:])
        assert (await replay.client.get(path + "/graph/result")).status_code == 409
        assert (await replay.client.get(path)).json()["last_error"] == current["last_error"]
        assert len(await replay.events(rid)) == len(settled)
    finally:
        await replay.close()
