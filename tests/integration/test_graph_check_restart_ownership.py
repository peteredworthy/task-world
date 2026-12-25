"""Restart recovery for a real built-in check and its disposable checkout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import psutil
import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.git import snapshot
from orchestrator.graph_runtime import (
    CheckWorkspaceOwnership,
    GraphController,
    GraphDispatchExecutor,
    OutboxDispatcher,
    ProcessQuiescenceError,
    recover,
    reconcile_runtime,
)
from tests.forked_python import ForkedPython
from tests.integration.test_graph_check_process_ownership import _append_check_graph, _repository
from tests.integration.test_graph_gate_restart_ownership import (
    _ExactProcess,
    _release_interrupted_gate,
    _wait_for_file,
)
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    SequentialIds,
    _create_graph_run,
    _events,
    _routine,
    _workflow_events,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.xdist_group("forked_python_1")]

_EXECUTE_CHECK = """
import asyncio, sys
from pathlib import Path
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory
from orchestrator.graph_runtime import GraphController, GraphDispatchExecutor, OutboxDispatcher
from tests.integration.test_graph_run_driver import AgentFactory, FixedClock, SequentialIds

async def main():
    database, repo, run_id, artifacts = sys.argv[1:]
    sessions = create_session_factory(create_engine(Path(database)))
    clock = FixedClock()
    controller = GraphController(sessions, clock, SequentialIds(), auto_dispatch=False)
    executor = GraphDispatchExecutor(
        sessions, controller, AgentFactory({}, []), worktree_path=Path(repo),
        artifact_store=FilesystemArtifactStore(Path(artifacts)),
    )
    await controller.handle_command(
        run_id, await controller.current_position(run_id), "schedule_tick",
        {"max_grants": 1, "lease_seconds": 3600, "base_snapshot_id": "routine-snapshot"},
    )
    await OutboxDispatcher(sessions, executor, clock).dispatch_pending(run_id=run_id)
    await executor.wait_for_all()

asyncio.run(main())
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "--no-pager", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path) -> None:
    _git(repo, "add", ".")
    _git(
        repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "setup"
    )


async def test_replacement_reconciles_check_only_after_process_group_exits(tmp_path: Path) -> None:
    await _exercise_check_workspace(tmp_path, "check")


async def test_restart_waits_for_the_exited_supervisor_group_to_disappear(tmp_path: Path) -> None:
    """An exited but unreaped leader still reserves the check's process group."""
    engine = create_engine(tmp_path / "restart.db")
    await init_db(engine)
    owner = CheckWorkspaceOwnership(
        create_session_factory(engine),
        run_id="restart",
        node_id="check",
        execution_id="exec",
        lease_id="lease",
        lease_generation=1,
        now=lambda: datetime.now(UTC),
    )
    argv = [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"]
    try:
        await owner.claim(tmp_path, None)
        await owner.intent(argv=argv, source="check", timeout_seconds=10, cwd=tmp_path)
        # Keep control of reaping so the exit window is deterministic.
        with subprocess.Popen(
            argv, cwd=tmp_path, stdin=subprocess.PIPE, start_new_session=True
        ) as child:
            assert child.stdin is not None
            await owner.started(child.pid)
            waiting = asyncio.create_task(owner.wait_for_supervisor_exit())
            try:
                async with asyncio.timeout(5):
                    while owner.receipt.reason is None:
                        assert not waiting.done()
                        await asyncio.sleep(0.01)
                    child.stdin.close()
                    process = psutil.Process(child.pid)
                    while process.status() != psutil.STATUS_ZOMBIE:
                        await asyncio.sleep(0.01)
                done, _ = await asyncio.wait({waiting}, timeout=0.35)
                assert not done, "restart returned while the check group still existed"
            finally:
                child.stdin.close()
                await asyncio.to_thread(child.wait, timeout=5)
                await asyncio.wait_for(waiting, timeout=3)
            assert child.returncode == 0
            with pytest.raises(ProcessLookupError):
                os.killpg(child.pid, 0)
    finally:
        await engine.dispose()


async def test_dependency_installation_fences_replacement_executor(tmp_path: Path) -> None:
    await _exercise_check_workspace(tmp_path, "dependency")


async def test_interrupted_git_preparation_stays_reserved(tmp_path: Path) -> None:
    await _exercise_check_workspace(tmp_path, "preparation")


async def test_interrupted_git_removal_stays_reserved(tmp_path: Path) -> None:
    await _exercise_check_workspace(tmp_path, "cleanup")


async def test_healthy_check_publishes_result_and_settles_checkout(tmp_path: Path) -> None:
    await _exercise_check_workspace(tmp_path, "healthy")


async def _exercise_check_workspace(
    tmp_path: Path, phase: Literal["check", "dependency", "preparation", "cleanup", "healthy"]
) -> None:
    if phase == "dependency" and shutil.which("npm") is None:
        pytest.skip("npm is needed for the dependency installation case")
    repo, captured = _repository(tmp_path)
    database = tmp_path / "check.db"
    artifacts = tmp_path / "artifacts"
    app = create_app(db_path=str(database), artifact_project_root=repo)
    await init_db(app.state.engine)
    sessions = app.state.session_factory
    run_id = "check-restart"
    marker, release = tmp_path / "entered", tmp_path / "release"
    environment = {**os.environ, "npm_config_offline": "true"}
    git_phase = {"preparation": "workspace_preparing", "cleanup": "workspace_cleanup"}.get(phase)
    code = (
        "import os,sys,time; from pathlib import Path; "
        f"marker=Path({str(marker)!r}); "
        "marker.with_suffix('.tmp').write_text(f'{os.getpid()}\\n{os.getcwd()}'); "
        "marker.with_suffix('.tmp').replace(marker); "
        f"release=Path({str(release)!r}); deadline=time.monotonic()+30;\n"
        "while not release.exists():\n"
        "    if time.monotonic() > deadline: raise SystemExit(1)\n"
        "    time.sleep(.02)\n"
    )
    command = shlex.join([sys.executable, "-c", code])
    if phase == "dependency":
        name = "check-ownership-probe"
        (repo / "package.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "version": "1.0.0",
                    "scripts": {"preinstall": command, "test": "true"},
                }
            )
        )
        (repo / "package-lock.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "version": "1.0.0",
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": name, "version": "1.0.0"},
                    },
                }
            )
        )
        _commit(repo)
        captured = snapshot(repo, "dependency setup")
        command = "npm test"
    if phase == "preparation":
        (repo / ".gitattributes").write_text("candidate.txt filter=restart-probe\n")
        _commit(repo)
        captured = snapshot(repo, "checkout filter")
        _git(
            repo,
            "config",
            "filter.restart-probe.smudge",
            shlex.join(
                [
                    sys.executable,
                    "-c",
                    code + "sys.stdout.buffer.write(sys.stdin.buffer.read())",
                ]
            ),
        )
        _git(repo, "config", "filter.restart-probe.required", "true")
        command = "true"

    if phase == "cleanup":
        # Hold the real Git invocation at its removal boundary. The wrapper
        # execs Git after release and uses the checkout argument as the probe cwd.
        git = shutil.which("git")
        assert git is not None
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "git"
        marker_code = code.replace("os.getcwd()", "sys.argv[-1]")
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if args[-4:-2] == ['worktree', 'remove']:\n"
            f"    exec({marker_code!r})\n"
            f"os.execv({git!r}, [{git!r}, *args])\n"
        )
        wrapper.chmod(0o700)
        environment["PATH"] = f"{bin_dir}{os.pathsep}{environment['PATH']}"
        command = "true"

    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    await _append_check_graph(sessions, run_id, captured, command)
    previous = ForkedPython(
        _EXECUTE_CHECK,
        str(database),
        str(repo),
        run_id,
        str(artifacts),
        env=environment,
    )
    child = supervisor = None
    checkout = None

    async def receipts():
        return [
            event["payload"]
            for event in await _workflow_events(sessions, run_id)
            if event["event_type"] == "graph_check_workspace_observed"
        ]

    try:
        await _wait_for_file(marker, previous)
        pid, checkout_text = marker.read_text().splitlines()
        checkout = Path(checkout_text).resolve()
        child = _ExactProcess.capture(int(pid))
        if git_phase is None:
            supervisor = _ExactProcess.capture(os.getpgid(child.pid))
        clock = FixedClock()
        controller = GraphController(sessions, clock, SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(artifacts),
        )
        outbox = OutboxDispatcher(sessions, executor, clock)
        route = f"/api/runs/{run_id}/graph/nodes/check-1"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            before = (await client.get(route)).json()["active_lease"]
            assert before["state"] == "active"
            live = await receipts()
            owner = live[-1]
            assert owner["run_id"] == run_id
            assert owner["node_id"] == before["node_id"] == "check-1"
            assert owner["lease_id"] == before["lease_id"]
            assert owner["execution_id"] == before["execution_id"]
            assert owner["lease_generation"] == before["generation"]
            assert Path(owner["checkout"]) == checkout
            assert live[0]["state"] == "workspace_preparing"
            if supervisor is not None:
                intent, started = (item["process"] for item in live[-2:])
                assert intent["state"] == "intent"
                assert started["state"] == "started"
                assert started["source"] == ("dependency" if phase == "dependency" else "check")
                argv = (
                    ["npm", "ci", "--prefer-offline", "--no-audit", "--no-fund"]
                    if phase == "dependency"
                    else ["/bin/sh", "-c", command]
                )
                digest = hashlib.sha256(json.dumps(argv).encode()).hexdigest()
                assert intent["argv_sha256"] == started["argv_sha256"] == digest
                assert started["timeout_seconds"] == (180 if phase == "dependency" else 10)
                assert started["cwd"] == str(checkout)
                assert started["process_group_id"] == supervisor.pid
                assert started["process_create_time"] == supervisor.create_time
            else:
                assert owner["state"] == git_phase
                if phase == "preparation":
                    assert owner["process"] is None
                else:
                    assert owner["process"]["state"] == "settled"

            if phase == "healthy":
                release.touch()
                assert await asyncio.wait_for(previous.wait(), timeout=15) == 0
                assert any(
                    event.event_type == "output_record_accepted"
                    and event.payload.get("producer_node_id") == "check-1"
                    and event.payload["value"].get("status") == "passed"
                    for event in await _events(sessions, run_id)
                )
            else:
                previous.kill()
                await previous.wait()
                with pytest.raises(ProcessQuiescenceError) as blocked:
                    report = await recover(
                        sessions, outbox, run_id=run_id, defer_agent_dispatch=True
                    )
                    await reconcile_runtime(controller, executor, report, outbox)
                assert str(checkout) in str(blocked.value)
                assert (await client.get(route)).json()["active_lease"] == before
                assert checkout.is_dir()
                if supervisor is not None:
                    assert "still present" in str(blocked.value)
                    assert str(supervisor.pid) in str(blocked.value)
                    assert os.getpgid(child.pid) == supervisor.pid

                await _release_interrupted_gate(previous, release, child, supervisor)
                if git_phase is not None:
                    with pytest.raises(
                        ProcessQuiescenceError, match=f"{git_phase} was interrupted"
                    ):
                        await recover(sessions, outbox, run_id=run_id, defer_agent_dispatch=True)
                    assert (await client.get(route)).json()["active_lease"] == before
                    # Git may have removed the checkout. The owner root and
                    # lease remain reserved without a durable Git receipt.
                    assert Path(owner["workspace_root"]).is_dir()
                    assert (await receipts())[-1]["state"] == git_phase
                    return

                report = await recover(sessions, outbox, run_id=run_id, defer_agent_dispatch=True)
                await reconcile_runtime(controller, executor, report, outbox)
                evidence = await _events(sessions, run_id)
                assert any(
                    event.event_type == "output_record_accepted"
                    and event.payload.get("producer_node_id") == "check-1"
                    and event.payload["record_type"] == "recovery_plan"
                    and event.payload["value"]["action"] == "retry"
                    and event.payload["value"]["retry_basis"] == "check_workspace_settled"
                    for event in evidence
                )

            assert not checkout.exists()
            assert (await client.get(route)).json()["active_lease"] is None
            settled = (await receipts())[-1]
            assert settled["state"] == "workspace_settled"
            assert settled["ownership_id"] == owner["ownership_id"]
            assert settled["process"]["state"] == "settled"
    finally:
        await _release_interrupted_gate(previous, release, child, supervisor)
        if checkout is not None:
            if checkout.exists():
                _git(repo, "worktree", "remove", "--force", str(checkout))
            if (
                checkout.name == "snapshot"
                and checkout.parent.name.startswith("orchestrator-check-snapshot-")
                and checkout.parent.exists()
            ):
                shutil.rmtree(checkout.parent)
        await app.state.engine.dispose()
