"""Kill the serving process at durable submission, check and Git boundaries.

One server process holds one run at each boundary and is killed once. One
replacement process then recovers every run. Each run starts from prepared
history, just before the step in which its server dies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
import json
import logging
import os
from pathlib import Path
import shutil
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

from orchestrator.config import AgentRunnerType, ProgramCommand, RoutineConfig, RoutineSource
from orchestrator.db import create_engine, create_session_factory
from orchestrator.graph import (
    EventEnvelope,
    build_projection,
    execution_attempts_view,
    leases_view,
    pending_clarifications_view,
    program_result,
    task_units_view,
)
from orchestrator.graph_runtime import (
    CrashBarrierObservation,
    CrashBarrierPoint,
    DisabledCrashBarrier,
    GraphEventStore,
    read_graph_lifecycle_view,
)
from orchestrator.runners import (
    ExecutionContext,
    ExecutionResult,
    SubmissionInvocation,
    SubmissionRejectedError,
    agent_factory,
)
from orchestrator.workflow import GraphRunFinalizer
from orchestrator.workflow.errors import RunFinalizationError
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _commit_file, _git, _init_repo
from tests.integration.prepared_journeys import ProgramApp, ScriptedRunner
from tests.integration.test_graph_sequential_product_path import (
    _make_joined_harness,
    _ScriptedAgent,
)
from tests.unit.graph_program_harness import Files, ProgramRun, Turn, routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(300)]

BASE = "delivery-base"
INVENTORY = {"names": ["a", "b"], "quality": "confirmed"}

# Where each run's first server dies: the node, and the crash barrier it meets.
# An unanswered node has no barrier. Its agent holds a reply it has not sent.
BARRIERS: dict[str, tuple[CrashBarrierPoint | None, str]] = {
    "binding": ("pre_stage", "program-plan-1"),
    "expansion": ("after_commit_pre_ack", "program-plan-1"),
    "revision": ("after_commit_pre_ack", f"verifier-{BASE}"),
    "staging": ("after_witness_pre_finalization", f"worker-{BASE}"),
    "unanswered": (None, "program-summarize"),
    "staged-answer": ("after_witness_pre_finalization", "program-summarize"),
}


# -- the history each run already has ---------------------------------------------------


def _passed(packet: dict[str, Any]) -> dict[str, Any]:
    return {
        "verdict": "passed",
        "reason": "The requested files are on the accepted tree.",
        "coverage": packet["coverage"],
        "evidence": list(packet["sources"]),
    }


def _proposal(packet: dict[str, Any]) -> dict[str, Any]:
    """The base file first, then the one that depends on it."""
    key = "dependent" if packet["accepted"] else "base"
    return {
        "because": f"The accepted tree lacks {key}.",
        "evidence": list(packet["sources"]),
        "finish": key == "dependent",
        "work": {
            "key": key,
            "objective": f"Add {key}.",
            "scope": [f"{key}.txt"],
            "covers": ["specification"],
            "needs": packet["required_needs"],
        },
    }


def _play(turn: Turn) -> Any:
    if turn.node == "program-inventory":
        return {"observations": ["The repository has no base file."]}
    if turn.node == "program-read":
        return INVENTORY
    if turn.node == "program-audit":
        return _passed(turn.packet())
    if turn.node.startswith("program-plan-"):
        return _proposal(turn.packet())
    if turn.kind == "verifier":
        return {item.partition(":")[0]: ("A", "Correct") for item in turn.context.requirements}
    key = turn.node.removeprefix("worker-delivery-")
    turn.files[f"{key}.txt"] = f"{key}-ok\n".encode()
    return None


def _command(root: Path, name: str) -> list[str]:
    """A command that records its process, then runs until the test releases it."""
    code = """
import json, os, sys, time
from pathlib import Path
name, root = sys.argv[2], Path(sys.argv[1])
with (root / (name + ".runs")).open("a") as output:
    print(json.dumps([os.getpid(), os.getpgrp(), os.getcwd()]), file=output)
deadline = time.monotonic() + 60
while not (root / (name + ".release")).exists():
    if time.monotonic() > deadline: raise SystemExit(1)
    time.sleep(.02)
print('{"names":["observed"]}')
"""
    return [sys.executable, "-I", "-c", code, str(root), name]


def _routine(name: str) -> dict[str, Any]:
    if name in {"unanswered", "staged-answer"}:
        source = routine_source("read-inventory")
        schema = source["graph"]["contracts"]["inventory"]["schema"]
        schema["properties"]["quality"] = {"type": "string", "enum": ["confirmed", "unknown"]}
        schema["required"].append("quality")
    elif name in {*BARRIERS, "commit"}:
        fixed = name not in {"binding", "expansion"}
        source = routine_source("feature-delivery-fixed" if fixed else "feature-delivery")
        if fixed and name != "commit":
            graph = source["graph"]
            graph["work"] = graph["work"][:1]
            graph["checks"] = graph["work"][0].pop("checks")
            del graph["requirements"]["dependent"]
    else:
        inventory = routine_source("read-inventory")["graph"]["contracts"]["inventory"]
        source = {
            "name": "Observe",
            "graph": {
                "version": 1,
                "contracts": {"inventory": inventory},
                "nodes": {"read": {"kind": "command", "binding": name, "output": "data"}},
                "result": {"from": "read.data", "contract": "inventory"},
            },
        }
    return {**source, "id": name}


def _committed(repo: Path) -> Files:
    return {path.name: path.read_bytes() for path in repo.glob("*.md")}


def _history(name: str, commands: dict[str, list[str]], files: Files) -> ProgramRun:
    run = ProgramRun(
        RoutineConfig.model_validate(_routine(name)),
        commands,
        specification=files["SPEC.md"].decode(),
        seed_files=files,
    ).start()
    if name in BARRIERS:
        return run.drive(_play, before=BARRIERS[name][1])
    return run.drive(_play) if name == "commit" else run


# -- the server process -----------------------------------------------------------------


class _StopAtBoundary(DisabledCrashBarrier):
    def __init__(self, root: Path, names: dict[str, str]) -> None:
        self.root, self.names = root, names

    async def wait_if_armed(
        self,
        *,
        run_id: str,
        execution_id: str,
        point: CrashBarrierPoint,
        observation: CrashBarrierObservation | None = None,
    ) -> None:
        name = self.names[run_id]
        node = observation.node_id if observation else None
        if BARRIERS.get(name) == (point, node):
            (self.root / f"{name}.cut").write_text(execution_id)
            await asyncio.Event().wait()


def _packet(prompt: str) -> dict[str, Any]:
    return json.JSONDecoder().raw_decode(prompt.split("Program input:\n", 1)[1])[0]


def _reply(execution: str, outputs: dict[str, Any]) -> SubmissionInvocation:
    return SubmissionInvocation(
        execution_id=execution,
        answer_attempt_id="reply-" + execution,
        transport_channel="scripted",
        transport_session_id="turn-" + execution,
        transport_request_id="submit-" + execution,
        arguments={"outputs": outputs},
    )


async def _serve(root: Path, phase: str) -> None:
    """Register scripted agents only in the disposable server's process."""
    names: dict[str, str] = json.loads((root / "names.json").read_text())

    async def turn(context: ExecutionContext, submit: Any, grade: Any) -> ExecutionResult:
        name, node, execution = names[context.run_id], context.node_id, context.execution_id
        assert node and execution
        with (root / f"{phase}.launches").open("a") as output:
            print(json.dumps([name, node, execution, context.prompt]), file=output)
        if phase == "restart" and not node.startswith("program-"):
            # The boundary under test is behind this run. Its next task need not finish.
            await asyncio.Event().wait()
        if node == f"worker-{BASE}":
            (Path(context.working_dir) / "base.txt").write_text("base-ok\n")
            await submit()
        elif node == f"verifier-{BASE}":
            for requirement in context.requirements:
                await grade(requirement.partition(":")[0], "F", "FIX-BASE")
            await submit()
        elif node == "program-plan-1":
            answer = _proposal(_packet(context.prompt))
            await submit(_reply(execution, {"semantic_artifact": answer}))
        elif name == "staged-answer":
            await submit(_reply(execution, {"semantic_artifact": {"count": 2}}))
        elif phase == "first":
            unsent = _reply(execution, {"semantic_artifact": {"count": 99}})
            (root / "unsent.json").write_text(unsent.model_dump_json())
            (root / f"{name}.cut").write_text(execution)
            await asyncio.Event().wait()
        else:
            # A reply addressed to the dead execution arrives at its replacement.
            delayed = SubmissionInvocation.model_validate_json((root / "unsent.json").read_text())
            try:
                receipt = await submit(delayed)
            except SubmissionRejectedError as error:
                receipt = error.acknowledgement
            (root / "late-receipt.json").write_text(receipt.model_dump_json())
            if receipt.disposition == "rejected":
                await submit(_reply(execution, {"semantic_artifact": {"count": 2}}))
        return ExecutionResult(success=True)

    def install(app: FastAPI, url: str) -> None:
        if phase == "first":
            app.state.graph_crash_barrier = _StopAtBoundary(root, names)
        agent_factory.register(
            AgentRunnerType.CODEX_SERVER,
            lambda agent_runner_config, **options: _ScriptedAgent(turn, []),
            graph_capable=True,
        )

    async with running_graph_app(root, install) as client:
        address = root / f"{phase}.json"
        tmp = address.with_suffix(".tmp")
        tmp.write_text(json.dumps([str(client.base_url), client.headers["authorization"]]))
        tmp.replace(address)
        await asyncio.Event().wait()


@contextmanager
def _server(root: Path, phase: str) -> Iterator[tuple[httpx.Client, int]]:
    address = root / f"{phase}.json"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.integration.test_graph_commit_process_restart",
            str(root),
            phase,
        ],
        env={"PATH": os.environ["PATH"], "HOME": str(root)},
        start_new_session=True,
    )
    try:
        _until(address.exists, "server startup", process)
        url, auth = json.loads(address.read_bytes())
        with httpx.Client(
            base_url=url, headers={"Authorization": auth}, trust_env=False, timeout=30
        ) as client:
            yield client, process.pid
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            assert process.wait(timeout=10) == -signal.SIGKILL


def _until(
    reached: Callable[[], Any], what: str, process: subprocess.Popen[bytes] | None = None
) -> Any:
    deadline = time.monotonic() + 60
    while not (value := reached()):
        assert process is None or process.poll() is None, process.returncode
        assert time.monotonic() < deadline, f"{what} timed out"
        time.sleep(0.3)
    return value


def _text(path: Path) -> str:
    return path.read_text().strip() if path.exists() else ""


# -- one crash, one recovery ------------------------------------------------------------


@dataclass
class Owner:
    """The process that ran a check for the dead server."""

    process: psutil.Process
    group: int
    checkout: Path
    receipt: dict[str, Any]


@dataclass
class HeldCommit:
    """The commit Git made just before the server died."""

    checkout: Path
    base: str
    commit: str
    request: dict[str, Any]


@dataclass
class Restarted:
    """What each run had durably accepted when its server died, and afterwards."""

    root: Path
    runs: dict[str, ProgramApp]
    held: HeldCommit | None = None
    before: dict[str, list[EventEnvelope]] = field(default_factory=dict)
    after: dict[str, list[EventEnvelope]] = field(default_factory=dict)
    folded: dict[str, list[EventEnvelope]] = field(default_factory=dict)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    owners: dict[str, Owner] = field(default_factory=dict)
    receipts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def repo(self, name: str) -> Path:
        return self.runs[name].harness.repo

    def cut(self, name: str) -> str:
        return _text(self.root / f"{name}.cut")

    def launches(self, phase: str, name: str) -> list[list[str]]:
        lines = _text(self.root / f"{phase}.launches").splitlines()
        return [entry[1:] for entry in map(json.loads, lines) if entry[0] == name]

    def new(self, name: str, kind: str) -> list[EventEnvelope]:
        """Accepted by the replacement server. The earlier history must be unchanged."""
        before, after = self.before[name], self.after[name]
        assert after[: len(before)] == before
        return [event for event in after[len(before) :] if event.event_type == kind]


@pytest.fixture(scope="module")
def restarted(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Restarted]:
    root = tmp_path_factory.mktemp("restart")
    names = [*BARRIERS, "check-live", "check-expired", "commit"]
    state = Restarted(root, asyncio.run(_prepare(root, names)))
    (root / "names.json").write_text(json.dumps({r.run_id: n for n, r in state.runs.items()}))
    try:
        with _server(root, "first") as (client, first):
            _reach_every_boundary(state, client)
            # Freeze the server before letting one command exit. Its checkout
            # and process-start record outlive the command.
            os.kill(first, signal.SIGSTOP)
            (root / "check-expired.release").touch()
            state.owners["check-expired"].process.wait(timeout=8)
        state.before = asyncio.run(_stored(state))
        asyncio.run(_refuse_moved_branches(state))
        with _server(root, "restart") as (client, _second):
            _recover_every_run(state, client)
        state.after = asyncio.run(_stored(state))
        yield state
    finally:
        for name in ("check-live", "check-expired"):
            (root / f"{name}.release").touch()


async def _prepare(root: Path, names: list[str]) -> dict[str, ProgramApp]:
    """Create every run through the API, then give each one its accepted past."""

    async def no_agent(*_args: Any) -> None:
        raise AssertionError("preparation starts no agent")

    harness = await _make_joined_harness(
        root, None, scenario="restart", factory_override=ScriptedRunner(no_agent)
    )
    try:
        programs = root / "programs"
        programs.mkdir()
        _init_repo(programs)
        for name in names:
            source = yaml.safe_dump({"routine": _routine(name)})
            (programs / f"{name}.yaml").write_text(source)
        _git(["add", "-A"], programs)
        _git(["commit", "-m", "Install"], programs)
        commands = {name: [sys.executable, "-V"] for name in ("acceptance", "base-check")}
        commands |= {name: _command(root, name) for name in ("check-live", "check-expired")}
        state = harness.app.state
        state.routine_dirs = [(programs, RoutineSource.LOCAL)]
        state.global_config.program_commands = {
            name: ProgramCommand(argv=argv) for name, argv in commands.items()
        }
        _commit_file(harness.repo, "SPEC.md", "Add the base file.", "Specification")
        runs: dict[str, ProgramApp] = {}
        for name in names:
            # Each run owns its repository, as a stuck commit must block only itself.
            repo = root / "repos" / name
            shutil.copytree(harness.repo, repo)
            routine = _routine(name)
            runs[name] = ProgramApp(
                replace(harness, repo=repo),
                routine,
                grant=routine["graph"].get("preset") == "coding-v1",
            )
            await runs[name].create()
            await runs[name].adopt(_history(name, commands, _committed(repo)))
            if name == "commit":
                _hold_commit(repo)
        return runs
    finally:
        await harness.close()
        (root / "sequential-product-path-restart.db").rename(root / "orchestrator.db")


def _hold_commit(repo: Path) -> None:
    # A post-commit hook runs after Git atomically moves the branch. Hold Git
    # there so the server cannot record success before it is killed.
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(
        "#!/bin/sh\n"
        'case "$(git log -1 --format=%s)" in "Finalize graph run "*) ;; *) exit 0 ;; esac\n'
        'git rev-parse HEAD > "$(git rev-parse --git-common-dir)/committed"\n'
        "exec sleep 120\n"
    )
    hook.chmod(0o700)


async def _stored(state: Restarted) -> dict[str, list[EventEnvelope]]:
    """Every stored event. The server's checkpoint must equal a fresh fold of them."""
    engine = create_engine(state.root / "orchestrator.db")
    try:
        async with create_session_factory(engine)() as session:
            store = GraphEventStore(session)
            histories = {}
            for name, run in state.runs.items():
                projection, _, _ = await store.load_projection_with_tail(
                    run.run_id, persist_checkpoint=False
                )
                folded = await store.read_run_projection(run.run_id)
                assert projection == build_projection(folded)
                state.folded[name] = folded
                histories[name] = await store.read_run(run.run_id)
                full = build_projection(histories[name])
                for view in (leases_view, execution_attempts_view, pending_clarifications_view):
                    assert view(full) == view(projection)
            return histories
    finally:
        await engine.dispose()


def _activity(client: httpx.Client, path: str, kind: str) -> list[dict[str, Any]]:
    params = {"event_type": kind, "payload_mode": "full", "limit": 100}
    page = client.get(path + "/activity", params=params).raise_for_status().json()
    assert not page["has_more"]
    return [event["payload"] for event in page["events"]]


def _reach_every_boundary(state: Restarted, client: httpx.Client) -> None:
    for name in BARRIERS:
        _until(partial(state.cut, name), f"{name} boundary")
    for name in ("check-live", "check-expired"):
        started = _until(partial(_text, state.root / f"{name}.runs"), f"{name} command")
        pid, group, checkout = json.loads(started)
        path = state.runs[name].path
        receipt = _activity(client, path, "graph_check_workspace_observed")[-1]
        state.owners[name] = Owner(psutil.Process(pid), group, Path(checkout), receipt)
    repo, path = state.repo("commit"), state.runs["commit"].path
    commit = _until(partial(_text, repo / ".git/committed"), "final commit")
    run = client.get(path).raise_for_status().json()
    assert run["status"] == "finalizing", run["last_error"]
    (request,) = _activity(client, path, "run_worktree_commit_requested")
    assert not _activity(client, path, "run_worktree_commit_completed")
    base = _git(["rev-parse", "main"], repo)
    state.held = HeldCommit(Path(run["worktree_path"]), base, commit, request)


async def _refuse_moved_branches(state: Restarted) -> None:
    """While no server runs, move the branch twice, try to finalize, and move it back."""
    held, run_id = state.held, state.runs["commit"].run_id
    assert held
    (state.repo("commit") / ".git/hooks/post-commit").unlink()
    git = partial(_git, cwd=held.checkout)
    assert git(["rev-parse", "HEAD"]) == held.commit
    engine = create_engine(state.root / "orchestrator.db")
    sessions = create_session_factory(engine)

    async def refuse(reason: str) -> None:
        head = git(["rev-parse", "HEAD"])
        with pytest.raises(RunFinalizationError, match=reason):
            await GraphRunFinalizer(sessions).ensure_receipt(run_id)
        assert git(["rev-parse", "HEAD"]) == head
        async with sessions() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == (
                "finalization_failed"
            )

    try:
        git(["switch", "-c", "unrelated"])
        await refuse("branch differs")
        git(["switch", "-"])
        # Even a dirty checkout restoring the accepted bytes cannot authorize
        # a new commit on top of a different tree.
        output = held.checkout / "base.txt"
        output.write_text("foreign\n")
        git(["commit", "-am", "Unrelated work"])
        output.write_text("base-ok\n")
        await refuse("branch tree differs")
        git(["reset", "--hard", held.commit])
    finally:
        await engine.dispose()


def _recover_every_run(state: Restarted, client: httpx.Client) -> None:
    live = state.runs["check-live"].path
    kind = "graph_check_workspace_observed"
    waiting = _until(
        lambda: next((r for r in _activity(client, live, kind)[-1:] if r["reason"]), None),
        "notice of the live check owner",
    )
    # The replacement server knows the old command still owns the checkout.
    owner = state.owners["check-live"]
    assert waiting["process"] == owner.receipt["process"]
    assert not waiting["operator_attention_required"], waiting["reason"]
    assert os.getpgid(owner.process.pid) == owner.group
    assert owner.checkout.is_dir()
    assert len(_text(state.root / "check-live.runs").splitlines()) == 1
    (state.root / "check-live.release").touch()

    for name in ("expansion", "revision", "staging"):
        _until(partial(state.launches, "restart", name), f"{name} recovery")
    _until(lambda: state.launches("restart", "binding")[1:], "the first planned task")
    finished = ("unanswered", "staged-answer", "check-live", "check-expired", "commit")
    for name in finished:
        path = state.runs[name].path
        run = _until(partial(_stopped, client, path), f"{name} recovery")
        assert run["status"] == "completed", (name, run["status"], run["last_error"])
        _assert_settled(client, path)
        state.results[name] = client.get(path + "/graph/result").raise_for_status().json()
    for name in state.owners:
        state.receipts[name] = _activity(client, state.runs[name].path, kind)
    for outcome in ("requested", "completed", "failed"):
        kind = "run_worktree_commit_" + outcome
        state.receipts[outcome] = _activity(client, state.runs["commit"].path, kind)


def _stopped(client: httpx.Client, path: str) -> dict[str, Any] | None:
    run = client.get(path).raise_for_status().json()
    stopped = {"completed", "failed", "cancelled", "paused", "finalization_failed"}
    return run if run["status"] in stopped else None


def _assert_settled(client: httpx.Client, path: str) -> None:
    health = client.get(path + "/graph/runtime-health").raise_for_status().json()
    assert all(health["lease_counts"][name] == 0 for name in ("active", "expired", "suspended"))
    assert not health["semantic_workspace_issues"] and not health["gate_cleanup_issue"]
    scheduler = client.get(path + "/graph/scheduler").raise_for_status().json()
    assert not scheduler["truncated"] and not any(scheduler["scheduler"].values())
    assert client.get(path + "/pending-actions").raise_for_status().json() == []


# -- what recovery decided ----------------------------------------------------------------


def _executions(events: list[EventEnvelope], kind: str) -> list[str]:
    return [str(e.payload["execution_id"]) for e in events if e.event_type == kind]


def test_a_witnessed_worker_finishes_without_a_second_start(restarted: Restarted) -> None:
    _finished_without_a_second_start(restarted, "staging")
    # Its checks ran on the recovered candidate, so only then can its review start.
    ((node, _execution, prompt),) = restarted.launches("restart", "staging")
    assert node == f"verifier-{BASE}" and "base-check" in prompt
    (candidate,) = restarted.new("staging", "file_state_accepted")
    recovered = candidate.payload["git"]["commit_sha"] + ":base.txt"
    assert _git(["show", recovered], restarted.repo("staging")) == "base-ok"


def test_a_witnessed_answer_finishes_without_a_second_start(restarted: Restarted) -> None:
    _finished_without_a_second_start(restarted, "staged-answer")
    assert not restarted.launches("restart", "staged-answer")
    assert restarted.results["staged-answer"]["content"] == {"count": 2}


def _finished_without_a_second_start(restarted: Restarted, name: str) -> None:
    execution = restarted.cut(name)
    before = restarted.before[name]
    assert execution in _executions(before, "runner_completion_witnessed")
    assert execution not in _executions(before, "runner_execution_finalized")
    finalized = restarted.new(name, "runner_execution_finalized")
    assert [e.payload["execution_id"] for e in finalized][:1] == [execution]
    for kind in ("runner_baseline_recorded", "runner_submission_staged", "callback_accepted"):
        assert _executions(restarted.after[name], kind).count(execution) == 1, kind


def test_a_reply_to_a_dead_execution_cannot_answer_for_its_replacement(
    restarted: Restarted,
) -> None:
    original = restarted.cut("unanswered")
    before = restarted.before["unanswered"]
    assert original in _executions(before, "runner_baseline_recorded")
    assert original not in _executions(before, "runner_submission_staged")
    ((node, replacement, prompt),) = restarted.launches("restart", "unanswered")
    assert node == "program-summarize" and replacement != original
    assert _packet(prompt)["inputs"] == {"inventory": INVENTORY}
    late = json.loads(_text(restarted.root / "late-receipt.json"))
    assert late["disposition"] == "rejected"
    assert "execution does not match dispatch" in late["message"]
    assert restarted.results["unanswered"]["content"] == {"count": 2}
    assert [
        e.payload["execution_id"] for e in restarted.new("unanswered", "callback_accepted")
    ] == [replacement]
    assert not restarted.new("unanswered", "input_bound")
    assert (
        program_result(build_projection(restarted.after["unanswered"]))
        == restarted.results["unanswered"]
    )


def test_a_delivery_killed_before_its_first_plan_still_completes_both_changes(
    restarted: Restarted,
) -> None:
    """The replacement server makes the first plan and starts its task. What that server
    stored is then enough for the graph to finish: nothing it needs died with the first."""
    before = restarted.before["binding"]
    ports = [e.payload["to_port"] for e in before if e.event_type == "input_bound"]
    assert ports.count("input_inventory") == 1
    assert not restarted.launches("first", "binding")
    planned, started = restarted.launches("restart", "binding")
    assert planned[0] == "program-plan-1" and planned[1] != restarted.cut("binding")
    assert started[0] == f"worker-{BASE}"
    rebound = [e.payload["to_node_id"] for e in restarted.new("binding", "input_bound")]
    assert "program-plan-1" not in rebound

    # Continue with the events the runtime folds, from just before the parked task.
    (lease,) = [
        e
        for e in restarted.new("binding", "lease_granted")
        if e.payload["node_id"] == f"worker-{BASE}"
    ]
    stored = [e for e in restarted.folded["binding"] if e.position < lease.position]
    commands = {"acceptance": [sys.executable, "-V"]}
    run = replace(
        _history("binding", commands, _committed(restarted.repo("binding"))),
        run_id=restarted.runs["binding"].run_id,
        events=stored,
        state=build_projection(stored),
    ).drive(_play)
    accepted = [e for e in run.events if e.event_type == "graph_patch_accepted"]
    planners = [e.payload["proposed_by_node_id"] for e in accepted]
    assert planners == ["program-plan-1", "program-plan-2"]
    nodes = [e.payload["node_id"] for e in run.events if e.event_type == "node_created"]
    assert len(set(nodes)) == len(nodes)
    assert {"worker-delivery-base", "worker-delivery-dependent"} <= set(nodes)
    assert sorted(f.unit.revision for f in task_units_view(run.state).values()) == [1, 1]
    assert program_result(run.state)["content"]["verdict"] == "passed"
    (audit,) = run.seen("program-audit")
    assert (audit.files["base.txt"], audit.files["dependent.txt"]) == (
        b"base-ok\n",
        b"dependent-ok\n",
    )


def test_a_committed_plan_expands_the_graph_once(restarted: Restarted) -> None:
    assert "FIX-BASE" not in _took_effect_once(restarted, "expansion", "graph_patch_accepted")


def test_a_committed_review_opens_one_revision(restarted: Restarted) -> None:
    assert "FIX-BASE" in _took_effect_once(restarted, "revision", "task_revision_opened")


def _took_effect_once(restarted: Restarted, name: str, accepted: str) -> str:
    execution = restarted.cut(name)
    before = restarted.before[name]
    assert execution in _executions(before, "runner_execution_finalized")
    assert sum(e.event_type == accepted for e in before) == 1
    assert not restarted.new(name, accepted) and not restarted.new(name, "node_created")
    ((node, _execution, prompt),) = restarted.launches("restart", name)
    assert node == f"worker-{BASE}"
    return prompt


def test_a_live_check_owner_keeps_its_checkout_until_its_group_exits(restarted: Restarted) -> None:
    # `_recover_every_run` saw the replacement server wait for it.
    _checked_again(restarted, "check-live")


def test_a_check_whose_owner_already_exited_runs_again(restarted: Restarted) -> None:
    _checked_again(restarted, "check-expired")


def _checked_again(restarted: Restarted, name: str) -> None:
    owner = restarted.owners[name]
    first = owner.receipt
    assert first["process"]["process_group_id"] == owner.group
    assert (first["checkout"], first["process"]["state"]) == (str(owner.checkout), "started")
    assert not owner.checkout.exists()
    assert len(_text(restarted.root / f"{name}.runs").splitlines()) == 2
    assert restarted.results[name]["content"] == {"names": ["observed"]}
    assert len(restarted.new(name, "callback_accepted")) == 1
    receipts = restarted.receipts[name]
    finished = next(i for i, r in enumerate(receipts) if r["state"] == "workspace_settled")
    assert receipts[finished]["execution_id"] == first["execution_id"]
    assert receipts[finished]["process"]["state"] == "settled"
    assert {r["ownership_id"] for r in receipts[: finished + 1]} == {first["ownership_id"]}
    assert receipts[finished + 1]["ownership_id"] != first["ownership_id"]
    assert receipts[-1]["state"] == "workspace_settled"


def test_an_existing_final_commit_is_receipted_without_another_commit(
    restarted: Restarted,
) -> None:
    held, repo = restarted.held, restarted.repo("commit")
    assert held
    (receipt,) = restarted.receipts["completed"]
    assert receipt["head_before"] == held.request["head_before"] == held.base
    assert receipt["head_after"] == receipt["commit_sha"] == held.commit
    assert receipt["accepted_tree_sha"] == _git(["rev-parse", "HEAD^{tree}"], held.checkout)
    branch = f"orchestrator/run-{restarted.runs['commit'].run_id}"
    assert _git(["rev-parse", branch], repo) == held.commit
    assert _git(["rev-parse", "HEAD^"], held.checkout) == held.base
    for key in ("base", "dependent"):
        assert _git(["show", f"HEAD:{key}.txt"], held.checkout) == f"{key}-ok"
    assert _git(["rev-parse", "main"], repo) == held.base


def test_finalization_refuses_a_branch_that_moved_after_the_commit(restarted: Restarted) -> None:
    """Another branch with the same tree, then another tree under the accepted bytes."""
    assert restarted.held
    branch, tree = [receipt["error"] for receipt in restarted.receipts["failed"]]
    assert "branch differs" in branch and "tree differs" in tree
    # Neither refusal asked Git for a commit, and neither blocked the later receipt.
    assert restarted.receipts["requested"] == [restarted.held.request]


if __name__ == "__main__":
    logging.disable(logging.INFO)
    asyncio.run(_serve(Path(sys.argv[1]), sys.argv[2]))
