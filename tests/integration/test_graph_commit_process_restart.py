"""Kill the serving process at durable submission, check and Git boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from fastapi import FastAPI
import httpx
import psutil
import pytest
import yaml

from orchestrator.config import AgentRunnerType, ProgramCommand, RoutineSource
from orchestrator.db import create_engine, create_session_factory
from orchestrator.graph import (
    GraphProjection,
    build_projection,
    program_result,
    task_units_view,
    leases_view,
    execution_attempts_view,
    pending_clarifications_view,
)
from orchestrator.graph_runtime import (
    CrashBarrierObservation,
    CrashBarrierPoint,
    DisabledCrashBarrier,
    GraphEventStore,
)
from orchestrator.runners import (
    ExecutionContext,
    ExecutionResult,
    SubmissionInvocation,
    SubmissionRejectedError,
    agent_factory,
)
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _git, _init_repo, _commit_file
from tests.integration.test_backend_program import ROUTINES, install_program
from tests.integration.test_coding_program import PresetRunner
from tests.integration.test_graph_run_driver import GradingAgent, WritingSubmitAgent, _routine
from tests.integration.test_graph_sequential_product_path import _ScriptedAgent

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(150)]


class _StopAtBoundary(DisabledCrashBarrier):
    def __init__(self, address: Path) -> None:
        self.marker = address.with_suffix(".cut")
        self.point, self.node = {
            "staging": ("after_witness_pre_finalization", None),
            "receiver-staged": ("after_witness_pre_finalization", None),
            "binding": ("pre_stage", "program-plan-1"),
            "expansion": ("after_commit_pre_ack", "program-plan-1"),
            "revision": ("after_commit_pre_ack", "verifier-delivery-base"),
        }[address.stem]

    async def wait_if_armed(
        self,
        *,
        run_id: str,
        execution_id: str,
        point: CrashBarrierPoint,
        observation: CrashBarrierObservation | None = None,
    ) -> None:
        if point == self.point and (
            self.node is None or observation and observation.node_id == self.node
        ):
            self.marker.write_text(execution_id)
            await asyncio.Event().wait()


async def _delivery_turn(context: ExecutionContext, submit: Any, grade: Any) -> ExecutionResult:
    """Use the joined scenario's responses, with fresh context in each process."""
    runner = PresetRunner(grow=True)
    if context.node_role == "data_agent":
        execution = context.execution_id
        assert execution
        await submit(
            SubmissionInvocation(
                execution_id=execution,
                answer_attempt_id="reply-" + execution,
                transport_channel="scripted",
                transport_session_id="turn-" + execution,
                transport_request_id="submit-" + execution,
                arguments={"outputs": await runner.answer(context)},
            )
        )
        return ExecutionResult(success=True)
    if "FIX-BASE" in context.prompt:
        runner.attempts = 1
    return await runner.perform(context, submit, grade)


def _observer(root: Path) -> ProgramCommand:
    code = """
import json, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
with (root / "runs").open("a") as output:
    print(json.dumps([os.getpid(), os.getpgrp(), os.getcwd()]), file=output)
deadline = time.monotonic() + 60
while not (root / 'release').exists():
    if time.monotonic() > deadline: raise SystemExit(1)
    time.sleep(.02)
print('{"names":["observed"]}')
"""
    return ProgramCommand(argv=[sys.executable, "-I", "-c", code, str(root)], timeout_seconds=65)


async def _serve(root: Path, address: Path) -> None:
    """Register scripted agents only in the disposable server's process."""

    def runner_factory(
        agent_runner_config: dict[str, Any], **options: Any
    ) -> GradingAgent | WritingSubmitAgent:
        if options["phase"] == "verifying":
            return GradingAgent("A")
        return WritingSubmitAgent()

    def install(app: FastAPI, url: str) -> None:
        app.state.routine_dirs = [(root / "routines", RoutineSource.LOCAL)]
        app.state.global_config.program_commands = {"observe": _observer(root)}
        if address.stem in {
            "staging",
            "binding",
            "expansion",
            "revision",
            "receiver-staged",
        }:
            app.state.graph_crash_barrier = _StopAtBoundary(address)
        if (root / "routines" / "read-inventory.yaml").exists():

            async def read_inventory(
                context: ExecutionContext, submit: Any, _grade: Any
            ) -> ExecutionResult:
                packet = json.JSONDecoder().raw_decode(
                    context.prompt.split("Program input:\n", 1)[1]
                )[0]
                execution = context.execution_id
                assert execution
                with (root / "launches").open("a") as out:
                    print(packet["node"], execution, file=out)

                def reply(owner: str, **data: Any) -> SubmissionInvocation:
                    return SubmissionInvocation(
                        execution_id=owner,
                        answer_attempt_id="reply-" + owner,
                        transport_channel="scripted",
                        transport_session_id="turn-" + owner,
                        transport_request_id="submit-" + owner,
                        arguments={"outputs": {"semantic_artifact": data}},
                    )

                inventory = {"names": ["a", "b"], "quality": "confirmed"}
                if packet["node"] == "read":
                    assert "quality" in packet["receiver"]["schema"]["required"]
                    await submit(reply(execution, **inventory))
                else:
                    assert packet["inputs"] == {"inventory": inventory}
                    if address.stem == "receiver-bound":
                        (root / "delayed.json").write_text(
                            reply(execution, count=99).model_dump_json()
                        )
                        address.with_suffix(".cut").write_text(execution)
                        await asyncio.Event().wait()
                    else:
                        delayed = SubmissionInvocation.model_validate_json(
                            (root / "delayed.json").read_text()
                        )
                        assert delayed.execution_id != execution
                        try:
                            receipt = await submit(delayed)
                        except SubmissionRejectedError as error:
                            receipt = error.acknowledgement
                        (root / "delayed-receipt.json").write_text(receipt.model_dump_json())
                        if receipt.disposition == "rejected":
                            await submit(reply(execution, count=2))
                return ExecutionResult(success=True)

            agent_factory.register(
                AgentRunnerType.CODEX_SERVER,
                lambda agent_runner_config, **options: _ScriptedAgent(read_inventory, []),
                graph_capable=True,
            )
        if (root / "routines" / "feature-delivery.yaml").exists():
            check = "from pathlib import Path; assert Path('base.txt').read_text().strip() in ('base-ok','base-draft')"
            app.state.global_config.program_commands["acceptance"] = ProgramCommand(
                argv=[sys.executable, "-B", "-c", check]
            )
            agent_factory.register(
                AgentRunnerType.CODEX_SERVER,
                lambda agent_runner_config, **options: _ScriptedAgent(_delivery_turn, []),
                graph_capable=True,
            )
        agent_factory.register(AgentRunnerType.CLI_SUBPROCESS, runner_factory, graph_capable=True)

    async with running_graph_app(root, install) as client:
        tmp = address.with_suffix(".tmp")
        tmp.write_text(json.dumps([str(client.base_url), client.headers["authorization"]]))
        tmp.replace(address)
        await asyncio.Event().wait()


@contextmanager
def _server(root: Path, name: str) -> Iterator[tuple[httpx.Client, int]]:
    address = root / (name + ".json")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.integration.test_graph_commit_process_restart",
            str(root),
            str(address),
        ],
        env={"PATH": os.environ["PATH"], "HOME": str(root)},
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 40
        while not address.exists():
            assert process.poll() is None, process.returncode
            assert time.monotonic() < deadline, "server startup timed out"
            time.sleep(0.05)
        url, auth = json.loads(address.read_bytes())
        with httpx.Client(
            base_url=url, headers={"Authorization": auth}, trust_env=False, timeout=15
        ) as client:
            yield client, process.pid
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            assert process.wait(timeout=10) == -signal.SIGKILL


def _activity(client: httpx.Client, path: str, outcome: str) -> list[dict[str, Any]]:
    return _receipts(client, path, "run_worktree_commit_" + outcome)


def _receipts(client: httpx.Client, path: str, kind: str) -> list[dict[str, Any]]:
    params = {"event_type": kind, "payload_mode": "full", "limit": 100}
    page = client.get(path + "/activity", params=params).raise_for_status().json()
    assert not page["has_more"]
    return [event["payload"] for event in page["events"]]


def _events(client: httpx.Client, path: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    start = "0"
    while start != "null":
        page = client.get(
            path + "/graph/events",
            params={"from_position": start, "payload_mode": "full", "limit": 25},
        ).raise_for_status()
        events.extend(page.json())
        start = page.headers["x-next-position"]
    return events


def _create_fixture(root: Path, name: str, data: dict[str, Any]) -> Path:
    repo = root / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    install_program(root / "routines", name, yaml.safe_dump({"routine": data}))
    return repo


def _start(client: httpx.Client, name: str) -> str:
    created = client.post(
        "/api/runs",
        json={
            "routine_id": name,
            "repo_name": "fixture",
            "branch": "main",
            "agent_runner_type": "cli_subprocess",
            "agent_runner_config": {"command": "claude"},
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["routine_id"] == name
    path = "/api/runs/" + created.json()["id"]
    started = client.post(path + "/start")
    assert started.status_code == 202, started.text
    return path


def _read_marker(marker: Path, client: httpx.Client, path: str) -> str:
    deadline = time.monotonic() + 40
    while not marker.exists() or not marker.read_text().strip():
        run = client.get(path).raise_for_status().json()
        assert run["status"] not in {"paused", "failed", "completed"}, run["last_error"]
        assert time.monotonic() < deadline, run["status"]
        time.sleep(0.07)
    return marker.read_text().strip()


def _assert_settled(client: httpx.Client, path: str) -> None:
    before = _events(client, path)
    health = client.get(path + "/graph/runtime-health").raise_for_status().json()
    assert all(health["lease_counts"][name] == 0 for name in ("active", "expired", "suspended"))
    assert not health["semantic_workspace_issues"] and not health["gate_cleanup_issue"]
    scheduler = client.get(path + "/graph/scheduler").raise_for_status().json()
    assert not scheduler["truncated"] and not any(scheduler["scheduler"].values())
    pending = client.get(path + "/pending-actions").raise_for_status().json()
    assert pending == []
    assert _events(client, path) == before


def test_witnessed_worker_finishes_without_second_start(tmp_path: Path) -> None:
    routine = _routine()
    repo = _create_fixture(
        tmp_path, routine.id, routine.model_dump(mode="json", by_alias=True, exclude_none=True)
    )
    with _server(tmp_path, "staging") as (client, first):
        path = _start(client, routine.id)
        execution = _read_marker(tmp_path / "staging.cut", client, path)
        prefix = _events(client, path)
        assert sum(e["event_type"] == "runner_completion_witnessed" for e in prefix) == 1
        assert not any(e["event_type"] == "runner_execution_finalized" for e in prefix)
    rid = path.rsplit("/", 1)[-1]
    asyncio.run(_cold_replay(tmp_path, rid))
    with _server(tmp_path, "restart") as (client, second):
        _wait(client, path, "completed")
        events = _events(client, path)
        assert events[: len(prefix)] == prefix
        for kind in (
            "runner_baseline_recorded",
            "runner_submission_staged",
            "runner_completion_witnessed",
            "runner_execution_finalized",
            "callback_accepted",
        ):
            matches = [e for e in events if e["event_type"] == kind]
            assert len(matches) == 2 and matches[0]["payload"]["execution_id"] == execution, kind
        (receipt,) = _activity(client, path, "completed")
        assert _git(["show", receipt["commit_sha"] + ":graph-finalized.txt"], repo) == "accepted"
        _assert_settled(client, path)
        print(path, first, second, execution, receipt["commit_sha"])
    asyncio.run(_cold_replay(tmp_path, rid))


async def _cold_replay(root: Path, rid: str) -> GraphProjection:
    """Compare runtime checkpoint plus tail to a fresh fold with the server stopped."""
    engine = create_engine(root / "orchestrator.db")
    try:
        async with create_session_factory(engine)() as session:
            store = GraphEventStore(session)
            projection, _, _ = await store.load_projection_with_tail(rid, persist_checkpoint=False)
            assert projection == build_projection(await store.read_run_projection(rid))
            full = build_projection(await store.read_run(rid))
            assert leases_view(full) == leases_view(projection)
            assert execution_attempts_view(full) == execution_attempts_view(projection)
            assert pending_clarifications_view(full) == pending_clarifications_view(projection)
            return full
    finally:
        await engine.dispose()


@pytest.mark.timeout(300)
def test_named_delivery_restarts_after_binding_expansion_and_revision(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _commit_file(repo, "SPEC.md", "Preserve base-ok when adding dependent-ok.", "Specification")
    sha = install_program(tmp_path / "routines", "feature-delivery")
    launch = dict(
        repo_name="fixture",
        branch="main",
        routine_id="feature-delivery",
        agent_runner_type="codex_server",
        agent_runner_config={"model": "gpt-5.6-luna"},
    )
    previous: list[dict[str, Any]] = []
    pids: list[int] = []
    rid = ""
    path = ""
    for phase in ("binding", "expansion", "revision"):
        with _server(tmp_path, phase) as (client, pid):
            pids.append(pid)
            if phase == "binding":
                grant = client.post(
                    "/api/runs/reliable-plan-qualification",
                    json={"interaction_contract": "coding-v1", "launch": launch},
                )
                assert grant.status_code == 201, grant.text
                created = client.post(
                    "/api/runs",
                    json={
                        **launch,
                        "reliable_plan_qualification_reference": grant.json()["reference"],
                    },
                )
                assert created.status_code == 201, created.text
                assert created.json()["routine_sha"] == sha
                rid = created.json()["id"]
                path = "/api/runs/" + rid
                assert client.post(path + "/start").status_code == 202
            execution = _read_marker(tmp_path / (phase + ".cut"), client, path)
            events = _events(client, path)
            assert events[: len(previous)] == previous
            previous = events
            bound = [
                e
                for e in events
                if e["event_type"] == "input_bound" and e["payload"]["to_port"] == "input_inventory"
            ]
            assert len(bound) == 1 and bound[0]["payload"]["to_node_id"] == "program-plan-1"
            assert sum(e["event_type"] == "graph_patch_accepted" for e in events) == int(
                phase != "binding"
            )
            assert sum(e["event_type"] == "task_revision_opened" for e in events) == int(
                phase == "revision"
            )
            print(phase, pid, rid, execution, len(events), flush=True)
        asyncio.run(_cold_replay(tmp_path, rid))

    with _server(tmp_path, "final") as (client, pid):
        pids.append(pid)
        _wait(client, path, "completed", timeout=100)
        result = client.get(path + "/graph/result").raise_for_status().json()
        assert result["content"]["verdict"] == "passed"
        events = _events(client, path)
        assert events[: len(previous)] == previous
        assert len(set(pids)) == 4
        assert sum(e["event_type"] == "task_revision_opened" for e in events) == 1
        patches = [
            e["payload"]["proposed_by_node_id"]
            for e in events
            if e["event_type"] == "graph_patch_accepted"
        ]
        assert patches == ["program-plan-1", "program-plan-2"]
        nodes = [e["payload"]["node_id"] for e in events if e["event_type"] == "node_created"]
        assert len(set(nodes)) == len(nodes)
        assert nodes.count("worker-delivery-base") == nodes.count("worker-delivery-dependent") == 1
        (receipt,) = _activity(client, path, "completed")
        commit = receipt["commit_sha"]
        assert _git(["show", commit + ":base.txt"], repo) == "base-ok"
        assert _git(["show", commit + ":dependent.txt"], repo) == "dependent-ok"
        _assert_settled(client, path)
        print(rid, pids, sha, commit, receipt["accepted_tree_sha"], len(events))
    projection = asyncio.run(_cold_replay(tmp_path, rid))
    assert sorted(f.unit.revision for f in task_units_view(projection).values()) == [1, 2]
    assert program_result(projection) == result


def test_changed_receiver_rejects_delayed_delivery_and_recovers_staged_answer(
    tmp_path: Path,
) -> None:
    name = "read-inventory"
    value = yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())["routine"]
    schema = value["graph"]["contracts"]["inventory"]["schema"]
    schema["properties"]["quality"] = {"type": "string", "enum": ["confirmed", "unknown"]}
    schema["required"].append("quality")
    repo = _create_fixture(tmp_path, name, value)
    _commit_file(repo, "inventory.txt", "a\nb\n", "Add inventory")
    with _server(tmp_path, "receiver-bound") as (client, first):
        created = client.post(
            "/api/runs",
            json=dict(
                repo_name="fixture",
                branch="main",
                routine_id=name,
                agent_runner_type="codex_server",
            ),
        )
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        path = "/api/runs/" + rid
        assert client.post(path + "/start").status_code == 202
        original = _read_marker(tmp_path / "receiver-bound.cut", client, path)
        prefix = _events(client, path)
        assert any(
            e["event_type"] == "input_bound" and e["payload"]["to_port"] == "input_inventory"
            for e in prefix
        )
        assert not any(
            e["event_type"] == "runner_submission_staged"
            and e["payload"]["execution_id"] == original
            for e in prefix
        )
    asyncio.run(_cold_replay(tmp_path, rid))
    with _server(tmp_path, "receiver-staged") as (client, second):
        replacement = _read_marker(tmp_path / "receiver-staged.cut", client, path)
        assert replacement != original
        events = _events(client, path)
        assert events[: len(prefix)] == prefix
        assert any(
            e["event_type"] == "runner_completion_witnessed"
            and e["payload"]["execution_id"] == replacement
            for e in events
        )
    asyncio.run(_cold_replay(tmp_path, rid))
    with _server(tmp_path, "completed") as (client, third):
        _wait(client, path, "completed")
        result = client.get(path + "/graph/result").raise_for_status().json()
        assert result["content"] == {"count": 2}
        late = json.loads((tmp_path / "delayed-receipt.json").read_text())
        assert (
            late["disposition"] == "rejected"
            and "execution does not match dispatch" in late["message"]
        )
        assert [line.split()[0] for line in (tmp_path / "launches").read_text().splitlines()] == [
            "read",
            "summarize",
            "summarize",
        ]
        final = _events(client, path)
        assert final[: len(events)] == events
        assert sum(e["event_type"] == "callback_accepted" for e in final) == 2
        assert (
            sum(
                e["event_type"] == "input_bound" and e["payload"]["to_port"] == "input_inventory"
                for e in final
            )
            == 1
        )
        _assert_settled(client, path)
        print(rid, first, second, third, original, replacement, result)
    assert program_result(asyncio.run(_cold_replay(tmp_path, rid))) == result


def test_expired_check_owner_retries_after_exit_before_cleanup(tmp_path: Path) -> None:
    _interrupt_check(tmp_path, live=False)


def test_active_check_owner_reserves_checkout_until_group_exits(tmp_path: Path) -> None:
    _interrupt_check(tmp_path, live=True)


def _interrupt_check(root: Path, *, live: bool) -> None:
    _create_fixture(
        root,
        "observe",
        {
            "id": "observe",
            "name": "Observe",
            "graph": {
                "version": 1,
                "contracts": {
                    "inventory": {
                        "meaning": "Observed inventory",
                        "schema": {
                            "type": "object",
                            "required": ["names"],
                            "properties": {"names": {"type": "array", "items": {"type": "string"}}},
                            "additionalProperties": False,
                        },
                    }
                },
                "nodes": {"read": {"kind": "command", "binding": "observe", "output": "data"}},
                "result": {"from": "read.data", "contract": "inventory"},
            },
        },
    )
    release = root / "release"
    marker = root / "runs"
    try:
        with _server(root, "check") as (client, first):
            path = _start(client, "observe")
            pid, group, checkout = json.loads(_read_marker(marker, client, path))
            child = psutil.Process(pid)
            owner = _receipts(client, path, "graph_check_workspace_observed")[-1]
            assert owner["checkout"] == checkout
            assert owner["process"]["process_group_id"] == group
            assert owner["process"]["state"] == "started"
            if not live:
                # Freeze the parent before allowing the command to exit. The
                # checkout and process-start record outlive the command.
                os.kill(first, signal.SIGSTOP)
                release.touch()
                child.wait(timeout=8)
                assert Path(checkout).is_dir()
        rid = path.rsplit("/", 1)[-1]
        asyncio.run(_cold_replay(root, rid))
        with _server(root, "restart") as (client, second):
            if live:
                deadline = time.monotonic() + 12
                while True:
                    waiting = _receipts(client, path, "graph_check_workspace_observed")[-1]
                    if waiting["reason"]:
                        break
                    assert time.monotonic() < deadline, "replacement never acknowledged live owner"
                    time.sleep(0.08)
                assert waiting["process"] == owner["process"]
                assert not waiting["operator_attention_required"], waiting["reason"]
                assert os.getpgid(pid) == group
                assert Path(checkout).is_dir()
                assert len(marker.read_text().splitlines()) == 1
                release.touch()
            _wait(client, path, "completed")
            assert not Path(checkout).exists()
            assert len(marker.read_text().splitlines()) == 2
            assert client.get(path + "/graph/result").raise_for_status().json()["content"] == {
                "names": ["observed"]
            }
            events = _events(client, path)
            assert sum(e["event_type"] == "callback_accepted" for e in events) == 1
            assert not any(e["event_type"] == "runner_baseline_recorded" for e in events)
            receipts = _receipts(client, path, "graph_check_workspace_observed")
            finished = next(i for i, r in enumerate(receipts) if r["state"] == "workspace_settled")
            assert receipts[finished]["execution_id"] == owner["execution_id"]
            assert receipts[finished]["process"]["state"] == "settled"
            assert all(r["ownership_id"] == owner["ownership_id"] for r in receipts[: finished + 1])
            assert receipts[finished + 1]["ownership_id"] != owner["ownership_id"]
            assert receipts[-1]["state"] == "workspace_settled"
            _assert_settled(client, path)
            print(
                path,
                first,
                second,
                group,
                live,
                owner["execution_id"],
                receipts[-1]["execution_id"],
            )
        asyncio.run(_cold_replay(root, rid))
    finally:
        release.touch()


def _wait(client: httpx.Client, path: str, target: str, *, timeout: int = 40) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        run = client.get(path).raise_for_status().json()
        if run["status"] == target or run["status"] in {
            "completed",
            "failed",
            "cancelled",
            "paused",
            "finalization_failed",
        }:
            assert run["status"] == target, (run["status"], run["last_error"])
            return run
        assert time.monotonic() < deadline, (run["status"], run["last_error"])
        time.sleep(0.1)


def test_restart_refuses_different_branch_with_identical_tree(tmp_path: Path) -> None:
    _interrupt_finalization(tmp_path, "branch")


def test_restart_refuses_new_tree_with_dirty_accepted_bytes(tmp_path: Path) -> None:
    _interrupt_finalization(tmp_path, "tree")


def test_restart_receipts_existing_commit_without_retrying_git(tmp_path: Path) -> None:
    _interrupt_finalization(tmp_path, "none")


def _interrupt_finalization(tmp_path: Path, replacement: str) -> None:
    routine = _routine()
    repo = _create_fixture(
        tmp_path, routine.id, routine.model_dump(mode="json", by_alias=True, exclude_none=True)
    )
    original = _git(["rev-parse", "HEAD"], repo)
    # A post-commit hook runs after Git atomically moves the branch. Hold Git
    # there so the server cannot record success before the supervisor stops it.
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(
        "#!/bin/sh\n"
        'case "$(git log -1 --format=%s)" in "Finalize graph run "*) ;; *) exit 0 ;; esac\n'
        'git rev-parse HEAD > "$(git rev-parse --git-common-dir)/committed"\n'
        "exec sleep 120\n"
    )
    hook.chmod(0o700)
    marker = repo / ".git" / "committed"
    with _server(tmp_path, "launch") as (client, first):
        path = _start(client, routine.id)
        rid = path.rsplit("/", 1)[-1]
        run = _wait(client, path, "finalizing")
        checkout = Path(run["worktree_path"])
        deadline = time.monotonic() + 15
        while not marker.exists() or not marker.read_text().strip():
            assert time.monotonic() < deadline, "post-commit hook never entered"
            time.sleep(0.02)
        commit = marker.read_text().strip()
        assert _git(["rev-parse", "HEAD"], checkout) == commit
        assert _git(["rev-parse", "HEAD^"], checkout) == original
        assert _git(["show", "HEAD:graph-finalized.txt"], checkout) == "accepted"
        (request,) = _activity(client, path, "requested")
        assert request["head_before"] == original
        assert not _activity(client, path, "completed")

    asyncio.run(_cold_replay(tmp_path, rid))
    hook.unlink()
    if replacement == "branch":
        _git(["switch", "-c", "unrelated"], checkout)
    elif replacement == "tree":
        # Even a dirty checkout restoring the accepted bytes cannot authorize
        # a new commit on top of a different tree.
        output = checkout / "graph-finalized.txt"
        output.write_text("foreign\n")
        _git(["commit", "-am", "Unrelated work"], checkout)
        output.write_text("accepted\n")
    observed_head = _git(["rev-parse", "HEAD"], checkout)
    with _server(tmp_path, "restart") as (client, second):
        assert first != second
        if replacement == "none":
            _wait(client, path, "completed")
            (receipt,) = _activity(client, path, "completed")
            assert receipt["head_before"] == original
            assert receipt["head_after"] == receipt["commit_sha"] == commit
            assert receipt["accepted_tree_sha"] == _git(["rev-parse", "HEAD^{tree}"], checkout)
            assert _git(["rev-parse", f"orchestrator/run-{rid}"], repo) == commit
            assert not _activity(client, path, "failed")
            _assert_settled(client, path)
        else:
            run = _wait(client, path, "finalization_failed")
            assert replacement in run["last_error"]
            assert not _activity(client, path, "completed")
            assert len(_activity(client, path, "failed")) == 1
        assert _activity(client, path, "requested") == [request]
        assert _git(["rev-parse", "HEAD"], checkout) == observed_head
        assert _git(["rev-parse", "main"], repo) == original
        print(rid, first, second, replacement, commit, observed_head)
    asyncio.run(_cold_replay(tmp_path, rid))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    asyncio.run(_serve(Path(sys.argv[1]), Path(sys.argv[2])))
