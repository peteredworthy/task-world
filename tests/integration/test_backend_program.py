"""Start committed graph programs through the production launch and signal handlers."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from orchestrator.config import RoutineConfig, RoutineSource
from orchestrator.graph import build_projection, output_record_payloads_view
from orchestrator.runners import ExecutionContext
from tests.integration.git_helpers import _commit_file, _init_repo
from tests.integration.test_graph_sequential_product_path import (
    _DecisionRecordingFactory,
    _make_joined_harness,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(90)]
ROUTINES = Path(__file__).resolve().parents[2] / "routines"


def install_program(root: Path, name: str, text: str | None = None) -> str:
    root.mkdir(parents=True)
    _init_repo(root)
    source = text or (ROUTINES / name / "routine.yaml").read_text()
    return _commit_file(root, f"{name}.yaml", source, f"Install {name}")


class Reader(_DecisionRecordingFactory):
    async def _answer(self, context: ExecutionContext, **_: object) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        if packet["node"] == "read":
            assert packet["parameters"]["label"] == "001"
            assert "names" in packet["receiver"]["schema"]["required"]
            return {"semantic_artifact": {"names": ["one", "two"]}}
        assert packet["inputs"] == {"inventory": {"names": ["one", "two"]}}
        return {"semantic_artifact": {"count": len(packet["inputs"]["inventory"]["names"])}}


async def test_committed_receiver_runs_and_replays_on_public_path(tmp_path: Path) -> None:
    factory = Reader("program")
    harness = await _make_joined_harness(
        tmp_path, None, scenario="program", factory_override=factory
    )
    try:
        source = tmp_path / "programs"
        sha = install_program(source, "read-inventory")
        harness.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        payload = dict(
            repo_name="project",
            branch="main",
            routine_id="read-inventory",
            agent_runner_type="codex_server",
            config={"label": "001"},
        )
        for bad_request in (
            {"bad_typo": True},
            {"branch": "missing-branch"},
            {"repo_name": "missing-repo"},
        ):
            rejected = await harness.client.post("/api/runs", json={**payload, **bad_request})
            assert rejected.status_code == 422, (bad_request, rejected.status_code)
        for bad in (
            {"acceptance_command_timeout_seconds": "180"},
            {"unknown": True},
            {"label": 1},
            {"task_units": False},
        ):
            response = await harness.client.post("/api/runs", json={**payload, "config": bad})
            assert response.status_code == 422, response.text
            assert next(iter(bad)) in response.text
        assert (await harness.client.get("/api/runs")).json()["runs"] == []
        created = await harness.client.post("/api/runs", json=payload)
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        assert created.json()["routine_sha"] == sha
        assert created.json()["config"]["acceptance_command_timeout_seconds"] == 180
        (source / "read-inventory.yaml").write_text("invalid: true")
        assert (await harness.client.post(f"/api/runs/{rid}/start")).status_code == 202
        await harness.drain_start(rid)
        outcome = await harness.wait_driver(rid)
        run = (await harness.client.get(f"/api/runs/{rid}")).json()
        assert run["status"] == "completed", (run["last_error"], outcome)
        records = output_record_payloads_view(build_projection(await harness.events(rid)))
        facts = sorted(
            (v for v in records.values() if v.record_type == "semantic_artifact"),
            key=lambda v: v.producer_node_id,
        )
        assert len(facts) == 2
        assert facts[1].value.source_record_ids == [facts[0].record_id]
        result = await harness.client.get(f"/api/runs/{rid}/graph/result")
        assert result.status_code == 200, result.text
        assert result.json()["content"] == {"count": 2}
        assert result.json()["record_id"] == facts[1].record_id
        assert len(factory.execution_contexts) == 2
    finally:
        await harness.close()


def test_strict_graph_program_round_trip_and_rejection() -> None:
    value = yaml.safe_load((ROUTINES / "read-inventory/routine.yaml").read_text())["routine"]
    program = RoutineConfig.model_validate(value)
    assert RoutineConfig.model_validate(program.model_dump(mode="json", by_alias=True)) == program
    graph = value["graph"]
    for bad in (
        {"steps": []},
        {"unknown": True},
        {"graph": {**graph, "version": 2}},
        {"graph": {**graph, "version": True}},
        {"graph": {**graph, "extra": 5}},
        {"graph": {**graph, "result": {"from": "read.data", "contract": "count"}}},
    ):
        with pytest.raises(ValidationError):
            RoutineConfig.model_validate({**value, **bad})
