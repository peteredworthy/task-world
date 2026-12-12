"""Exercise shipped programs across the authenticated server and the scripted agent boundary."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient
import pytest
import uvicorn
import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import build_projection, program_result
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import ExecutionContext
from tests.integration.embedded_orchestrator import _EmbeddedServer, running_graph_app
from tests.integration.git_helpers import _commit_file, _git, _init_repo
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_graph_sequential_product_path import (
    _DecisionRecordingFactory,
    _make_joined_harness,
)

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


def _seed(repo: Path, missing: bool) -> str:
    if not (repo / "before.txt").exists():
        _commit_file(repo, "before.txt", "paper\n\npens\npaper\n", "Stock at open")
    return _commit_file(
        repo, "after.txt", "pens\n" if missing else "pens\npaper\n", "Stock at close"
    )


def _payload(name: str) -> dict[str, str]:
    return {
        "repo_name": "project",
        "routine_id": name,
        "branch": "main",
        "agent_runner_type": "codex_server",
    }


@asynccontextmanager
async def _serve_joined(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Keep the joined signal consumer as sole owner of process dispatch."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = _EmbeddedServer(
            uvicorn.Config(app, log_level="error", lifespan="off", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("server stopped during startup")
                    await asyncio.sleep(0.02)
            async with AsyncClient(
                base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", trust_env=False
            ) as client:
                yield client
        finally:
            server.should_exit = True
            await task


def _assert_lineage(events: list[Any], *, missing: bool, agent: bool) -> None:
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
    assert readers["after"]["value"]["content"] == {
        "names": ["pens"] if missing else ["pens", "paper"]
    }
    assert difference["value"]["source_record_ids"] == [
        readers["after"]["record_id"],
        readers["before"]["record_id"],
    ]
    assert report["value"]["source_record_ids"] == [difference["record_id"]]
    assert difference["value"]["content"] == {
        "missing": ["paper"] if missing else [],
        "summary": "" if missing else "No entries missing.",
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
        assert evidence["source"] == ("data_command" if missing else "condition_passthrough")
        assert (evidence["stdout_ref"] is not None) == missing
        assert (evidence["exit_code"] == 0) == missing


class _Readers(_DecisionRecordingFactory):
    async def _answer(self, context: ExecutionContext, **_: object) -> dict[str, Any]:
        packet = json.JSONDecoder().raw_decode(context.prompt.split("Program input:\n", 1)[1])[0]
        key = packet["node"].split("-")[-1]
        if key in {"before", "after"}:
            assert packet["inputs"] == {}
            values = (Path(context.working_dir) / f"{key}.txt").read_text().splitlines()
            return {"semantic_artifact": {"names": [line for line in values if line]}}
        assert key == "report" and packet["inputs"] == {
            "difference": {"missing": ["paper"], "summary": ""}
        }
        assert packet["sources"]["difference"]["producer"] == "program-difference"
        return {
            "semantic_artifact": {
                "missing": packet["inputs"]["difference"]["missing"],
                "summary": "Missing paper.",
            }
        }


async def test_mixed_readers_join_both_completion_orders_and_deliver_exact_difference(
    tmp_path: Path,
):
    observed = []
    for reverse in (False, True):
        root = tmp_path / str(reverse)
        root.mkdir()
        factory = _Readers("program")
        harness = await _make_joined_harness(
            root, None, scenario="program", factory_override=factory
        )
        try:
            head = _seed(harness.repo, True)
            source = root / "programs"
            text = (ROUTINES / MIXED / "routine.yaml").read_text()
            if reverse:
                # The worktree owner serializes leases. Reverse declaration order
                # and tie-breaking IDs while retaining identical receiving ports.
                data = yaml.safe_load(text)
                nodes = data["routine"]["graph"]["nodes"]
                after = nodes.pop("after")
                before = nodes.pop("before")
                data["routine"]["graph"]["nodes"] = {"a-after": after, "z-before": before, **nodes}
                nodes["difference"]["inputs"] = {
                    "after": {"from": "a-after.data", "contract": "inventory"},
                    "before": {"from": "z-before.data", "contract": "inventory"},
                }
                text = yaml.safe_dump(data, sort_keys=False)
            sha = install_program(source, MIXED, text)
            harness.app.state.routine_dirs = [(source, RoutineSource.LOCAL)]
            harness.app.state.global_config.program_commands = _bindings()
            async with _serve_joined(harness.app) as client:
                created = await client.post("/api/runs", json=_payload(MIXED))
                assert created.status_code == 201, created.text
                rid = created.json()["id"]
                assert created.json()["routine_sha"] == sha
                assert (await client.post(f"/api/runs/{rid}/start")).status_code == 202
                await harness.drain_start(rid)
                outcome = await harness.wait_driver(rid)
                run = (await client.get(f"/api/runs/{rid}")).json()
                assert run["status"] == "completed", (run["last_error"], outcome)
                events = await harness.events(rid)
                result = await client.get(f"/api/runs/{rid}/graph/result")
            assert result.status_code == 200, result.text
            assert result.json() == program_result(build_projection(events))
            assert result.json()["content"] == {"missing": ["paper"], "summary": "Missing paper."}
            _assert_lineage(events, missing=True, agent=True)
            assert _git(["rev-parse", "HEAD"], cwd=Path(run["worktree_path"])) == head
            observed.append(
                [context.node_id.split("-")[-1] for context in factory.execution_contexts]
            )
        finally:
            await harness.close()
    assert sorted(observed) == [["after", "before", "report"], ["before", "after", "report"]]


async def test_authenticated_server_runs_both_local_branches_without_model_starts(tmp_path: Path):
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

    receipts = {}
    async with running_graph_app(tmp_path, install) as client:
        for missing in (False, True):
            head = _seed(repo, missing)
            created = await client.post("/api/runs", json=_payload(LOCAL))
            assert created.status_code == 201, created.text
            rid = created.json()["id"]
            assert created.json()["routine_sha"] == sha
            started = await client.post(f"/api/runs/{rid}/start")
            assert started.status_code == 202, started.text
            async with asyncio.timeout(30):
                while True:
                    run = (await client.get(f"/api/runs/{rid}")).json()
                    if run["status"] in {"completed", "failed", "cancelled", "paused"}:
                        break
                    await asyncio.sleep(0.1)
            assert run["status"] == "completed", run["last_error"]
            async with apps[-1].state.session_factory() as session:
                events = await GraphEventStore(session).read_run(rid)
            result = await client.get(f"/api/runs/{rid}/graph/result")
            assert result.status_code == 200, result.text
            assert result.json() == program_result(build_projection(events))
            assert result.json()["content"] == {
                "missing": ["paper"] if missing else [],
                "summary": "Missing paper." if missing else "No entries missing.",
            }
            receipts[rid] = result.json()
            _assert_lineage(events, missing=missing, agent=False)
            assert _git(["rev-parse", "HEAD"], cwd=Path(run["worktree_path"])) == head
            assert not _git(["status", "--porcelain"], cwd=Path(run["worktree_path"]))
    async with running_graph_app(tmp_path, install) as client:
        for rid, value in receipts.items():
            result = await client.get(f"/api/runs/{rid}/graph/result")
            assert result.status_code == 200 and result.json() == value
