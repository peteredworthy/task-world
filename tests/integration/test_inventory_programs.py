"""Exercise shipped programs across the authenticated server and the scripted agent boundary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from fastapi import FastAPI
import pytest

from orchestrator.config import ProgramCommand, RoutineConfig, RoutineSource
from orchestrator.graph import build_projection, program_result
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import ExecutionContext
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _commit_file, _git, _init_repo
from tests.integration.prepared_journeys import Grade, program_app
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.unit.delivery_stories import program_input
from tests.unit.graph_program_harness import ProgramRun, Turn, routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(90)]

MIXED = "compare-inventories"
LOCAL = "compare-inventories-local"


def _bindings() -> dict[str, ProgramCommand]:
    script = ROUTINES.parent / "scripts/backend_recovery/inventories.py"
    config = json.loads(subprocess.check_output([sys.executable, str(script), "bindings"]))
    return {
        key: ProgramCommand.model_validate(value)
        for key, value in config["program_commands"].items()
    }


def _seed(repo: Path) -> str:
    _commit_file(repo, "before.txt", "paper\n\npens\npaper\n", "Stock at open")
    return _commit_file(repo, "after.txt", "pens\n", "Stock at close")


def _payload(name: str) -> dict[str, str]:
    return {
        "repo_name": "project",
        "routine_id": name,
        "branch": "main",
        "agent_runner_type": "codex_server",
    }


def _assert_lineage(events: list[Any], *, agent: bool) -> None:
    accepted = [
        event
        for event in events
        if event.event_type == "output_record_accepted"
        and event.payload["record_type"] == "semantic_artifact"
    ]
    assert len(accepted) == 4
    left, right, difference, report = [event.payload for event in accepted]
    readers = {v["producer_node_id"].split("-")[-1]: v for v in (left, right)}
    assert readers["before"]["value"]["content"] == {"names": ["paper", "pens", "paper"]}
    assert readers["after"]["value"]["content"] == {"names": ["pens"]}
    assert difference["value"]["source_record_ids"] == [
        readers["after"]["record_id"],
        readers["before"]["record_id"],
    ]
    assert report["value"]["source_record_ids"] == [difference["record_id"]]
    assert difference["value"]["content"] == {
        "missing": ["paper"],
        "summary": "",
    }
    leases = [
        e
        for e in events
        if e.event_type == "lease_granted" and e.payload["node_id"] == "program-difference"
    ]
    assert len(leases) == 1 and leases[0].position > accepted[1].position
    starts = [e for e in events if e.event_type == "runner_baseline_recorded"]
    assert len(starts) == (3 if agent else 0)
    assert not any(
        e.event_type == "output_record_accepted"
        and e.payload["record_type"] in {"check_result", "verification_report"}
        for e in events
    )
    if not agent:
        evidence = report["value"]["provenance"]
        assert evidence["source"] == "data_command"
        assert evidence["stdout_ref"] is not None and evidence["exit_code"] == 0


async def test_mixed_readers_join_and_deliver_the_exact_difference(tmp_path: Path) -> None:
    """The run is taken up once both readers' names are accepted: the real command joins
    them, and a real agent turn reports the difference."""
    bindings = _bindings()
    routine = routine_source(MIXED)

    def read_names(turn: Turn) -> dict[str, Any]:
        lines = turn.files[f"{turn.packet()['node']}.txt"].decode().splitlines()
        return {"names": [line for line in lines if line]}

    async def play(context: ExecutionContext, _checkout: Path, _grade: Grade) -> Any:
        packet = program_input(context.prompt)
        difference = {"missing": ["paper"], "summary": ""}
        assert packet["node"] == "report" and packet["inputs"] == {"difference": difference}
        return {"semantic_artifact": {**difference, "summary": "Missing paper."}}

    async with program_app(tmp_path, play, routine, {}) as app:
        app.harness.app.state.global_config.program_commands = bindings
        head = _seed(app.harness.repo)
        await app.create()
        history = ProgramRun(
            RoutineConfig.model_validate(routine),
            {name: list(command.argv) for name, command in bindings.items()},
            seed_files={
                name: (app.harness.repo / name).read_bytes() for name in ("before.txt", "after.txt")
            },
        )
        await app.adopt(history.start().drive(read_names, before="program-difference"))
        run = await app.finish()

        assert run["status"] == "completed", (run["last_error"], app.harness.outcomes)
        events = await app.events()
        result = await app.get("/graph/result")
        assert result == program_result(build_projection(events))
        assert result["content"] == {"missing": ["paper"], "summary": "Missing paper."}
        _assert_lineage(events, agent=True)
        assert _git(["rev-parse", "HEAD"], cwd=Path(run["worktree_path"])) == head


async def test_authenticated_server_runs_a_local_program_and_serves_it_after_a_restart(
    tmp_path: Path,
):
    repo = tmp_path / "repos/project"
    repo.mkdir(parents=True)
    _init_repo(repo)
    (tmp_path / "worktrees").mkdir()
    source = tmp_path / "programs"
    sha = install_program(source, LOCAL)
    apps: list[FastAPI] = []

    def install(app: FastAPI, _base_url: str):
        apps.append(app)
        app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
        app.state.global_config.program_commands = _bindings()

    async with running_graph_app(tmp_path, install) as client:
        head = _seed(repo)
        created = await client.post("/api/runs", json=_payload(LOCAL))
        assert created.status_code == 201, created.text
        path = f"/api/runs/{created.json()['id']}"
        assert created.json()["routine_sha"] == sha
        started = await client.post(path + "/start")
        assert started.status_code == 202, started.text
        async with asyncio.timeout(30):
            while True:
                run = (await client.get(path)).json()
                if run["status"] in {"completed", "failed", "cancelled", "paused"}:
                    break
                await asyncio.sleep(0.1)
        assert run["status"] == "completed", run["last_error"]
        async with apps[-1].state.session_factory() as session:
            events = await GraphEventStore(session).read_run(run["id"])
        result = await client.get(path + "/graph/result")
        assert result.status_code == 200, result.text
        assert result.json() == program_result(build_projection(events))
        assert result.json()["content"] == {"missing": ["paper"], "summary": "Missing paper."}
        _assert_lineage(events, agent=False)
        assert _git(["rev-parse", "HEAD"], cwd=Path(run["worktree_path"])) == head
        assert not _git(["status", "--porcelain"], cwd=Path(run["worktree_path"]))
    async with running_graph_app(tmp_path, install) as client:
        restarted = await client.get(path + "/graph/result")
        assert restarted.status_code == 200 and restarted.json() == result.json()
