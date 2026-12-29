"""Graph checks retain their checkout until their process group is settled."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

import psutil
import pytest
import uvloop

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.git import snapshot
from orchestrator.graph_runtime.check_execution import (
    CheckWorkspaceExecutionRequest,
    execute_check_workspace,
)

pytestmark = pytest.mark.graph_qualification


@cache
def _captured_repository() -> tuple[tempfile.TemporaryDirectory[str], Any]:
    """One captured candidate for this process, removed when the process exits."""
    directory = tempfile.TemporaryDirectory(prefix="orchestrator-test-check-")
    repo = Path(directory.name)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "candidate.txt").write_text("candidate\n")
    subprocess.run(["git", "add", "candidate.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "candidate",
        ],
        cwd=repo,
        check=True,
    )
    return directory, snapshot(repo, "check ownership")


def _repository(tmp_path: Path) -> tuple[Path, Any]:
    directory, captured = _captured_repository()
    return Path(shutil.copytree(directory.name, tmp_path / "repo")), captured


def _request(
    repo: Path, captured: Any, command: str, timeout: float = 8
) -> CheckWorkspaceExecutionRequest:
    return CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=command,
        command_text=command,
        shell=True,
        timeout_seconds=timeout,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
        expected_commit_sha=captured.commit_sha,
    )


def _live_process(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _wait_for_path(path: Path, task: asyncio.Task[Any]) -> None:
    async with asyncio.timeout(10):
        while not path.exists() or not path.read_text().strip():
            if task.done():
                await task
            await asyncio.sleep(0.01)


async def _release_child(pid_path: Path, release_path: Path) -> None:
    release_path.touch()
    if pid_path.exists():
        try:
            child = psutil.Process(int(pid_path.read_text().splitlines()[0]))
        except psutil.NoSuchProcess:
            return
        try:
            await asyncio.to_thread(child.wait, 5)
        except psutil.NoSuchProcess:
            pass


@pytest.mark.asyncio
async def test_check_success_waits_for_output_closed_group_child(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    pid_path = tmp_path / "child.pid"
    release_path = tmp_path / "release"
    code = (
        "import os,time; from pathlib import Path; "
        f"Path({str(pid_path)!r}).write_text(str(os.getpid())); "
        f"release=Path({str(release_path)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    marker = shlex.quote(str(pid_path))
    command = (
        f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} </dev/null >/dev/null 2>&1 & "
        f"while [ ! -s {marker} ]; do sleep .01; done"
    )
    try:
        result = await asyncio.wait_for(
            execute_check_workspace(
                _request(repo, captured, command), FilesystemArtifactStore(tmp_path / "artifacts")
            ),
            timeout=15,
        )
        assert result.status == "passed"
        assert not _live_process(int(pid_path.read_text()))
        assert not Path(result.worktree.path).exists()
    finally:
        await _release_child(pid_path, release_path)


@pytest.mark.asyncio
async def test_check_denied_cleanup_and_repeated_cancellation_retain_checkout(
    tmp_path: Path,
) -> None:
    repo, captured = _repository(tmp_path)
    pid_path = tmp_path / "child.pid"
    release_path = tmp_path / "release"
    code = (
        "import os,time; from pathlib import Path; "
        f"Path({str(pid_path)!r}).write_text(str(os.getpid())+'\\n'+os.getcwd()); "
        f"release=Path({str(release_path)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    denial = asyncio.Event()
    allow_signal = False

    def signal_group(pgid: int, sig: int) -> None:
        if sig != 0 and not allow_signal:
            denial.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        execute_check_workspace(
            _request(repo, captured, command, timeout=0.7),
            FilesystemArtifactStore(tmp_path / "artifacts"),
            process_group_signaler=signal_group,
        )
    )
    try:
        await _wait_for_path(pid_path, task)
        async with asyncio.timeout(10):
            await denial.wait()
        pid_text, checkout_text = pid_path.read_text().splitlines()
        assert not task.done()
        assert _live_process(int(pid_text))
        assert Path(checkout_text).is_dir()
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        assert _live_process(int(pid_text))
        assert Path(checkout_text).is_dir()
        allow_signal = True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 10)
        assert not _live_process(int(pid_text))
        assert not Path(checkout_text).exists()
    finally:
        allow_signal = True
        release_path.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _release_child(pid_path, release_path)


def test_check_completes_under_server_event_loop(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    result = uvloop.run(
        execute_check_workspace(
            _request(repo, captured, "printf check-out; printf check-err >&2", timeout=3),
            FilesystemArtifactStore(tmp_path / "artifacts"),
        )
    )
    assert result.status == "passed"
    assert result.stdout_output == "check-out"
    assert result.stderr_output == "check-err"


@pytest.mark.asyncio
async def test_check_distinguishes_launch_error_from_child_exit_127(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    missing = "task-world-deliberately-missing-executable"
    missing_result = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(repo),
            invocation=[missing],
            command_text=missing,
            shell=False,
            timeout_seconds=5,
            snapshot_id=captured.id,
            snapshot_ref=captured.ref,
            expected_commit_sha=captured.commit_sha,
        ),
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    assert missing_result.status == "failed"
    assert missing_result.classification == "tool_unavailable"
    assert missing_result.exit_code is None
    assert missing_result.process_launch_error is not None
    assert missing_result.process_launch_error.startswith("FileNotFoundError:")
    deliberate = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(repo),
            invocation=[sys.executable, "-c", "raise SystemExit(127)"],
            command_text="deliberate exit 127",
            shell=False,
            timeout_seconds=5,
            snapshot_id=captured.id,
            snapshot_ref=captured.ref,
            expected_commit_sha=captured.commit_sha,
        ),
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    assert deliberate.status == "failed"
    assert deliberate.classification == "failed"
    assert deliberate.exit_code == 127


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_dependency_preparation(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    provision_started = asyncio.Event()
    release_provision = asyncio.Event()
    checkout: Path | None = None

    async def boundary(operation: Callable[..., Any], *args: Any, **_kwargs: Any) -> Any:
        nonlocal checkout
        if operation.__name__ == "_plan_check_dependency_packages":
            workspace = args[0]
            checkout = Path(workspace.path)
            provision_started.set()
            await release_provision.wait()
        return await asyncio.to_thread(operation, *args)

    task = asyncio.create_task(
        execute_check_workspace(
            _request(repo, captured, "true"),
            FilesystemArtifactStore(tmp_path / "artifacts"),
            worktree_boundary=boundary,
        )
    )
    try:
        async with asyncio.timeout(10):
            await provision_started.wait()
        assert checkout is not None and checkout.is_dir()
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        assert checkout.is_dir()
        release_provision.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 10)
        assert not checkout.exists()
    finally:
        release_provision.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _append_check_graph(sessions: Any, run_id: str, captured: Any, command: str) -> None:
    from orchestrator.graph_runtime import GraphEventStore
    from tests.integration.test_graph_run_driver import _graph_event

    raw_events = [
        ("run_lifecycle_changed", {"to_state": "active"}),
        (
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "region-1",
            },
        ),
        (
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "snapshot_id": captured.id,
                "base_snapshot_id": "routine-snapshot",
                "git": {
                    "ref": captured.ref,
                    "commit_sha": captured.commit_sha,
                    "tree_sha": captured.tree_sha,
                },
                "verdict": "captured",
            },
        ),
        (
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "file_state_record_ids": ["file-state-1"],
                "value": {"summary": "candidate", "file_state_record_ids": ["file-state-1"]},
            },
        ),
        (
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "role": "batch_check",
                "state": "planned",
                "task_region_id": "region-1",
                "base_snapshot_selection": "candidate_under_test",
                "command_definition": {"id": "check-1", "cmd": command, "timeout_seconds": 10},
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "candidate-check",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "candidate-check",
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
                "bound_at_position": 7,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "file-state-check",
                "from_node_id": "worker-1",
                "from_port": "file_state",
                "to_node_id": "check-1",
                "to_port": "file_state",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "file-state-check",
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
                "bound_at_position": 9,
            },
        ),
    ]
    events = [
        _graph_event(run_id, index, name, payload)
        for index, (name, payload) in enumerate(raw_events, 1)
    ]
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()


@pytest.mark.asyncio
async def test_graph_check_keeps_api_lease_and_checkout_until_denied_cleanup_settles(
    tmp_path: Path,
) -> None:
    """A real graph check cannot publish success while its child remains alive."""
    from httpx import ASGITransport, AsyncClient

    from orchestrator.api import create_app
    from orchestrator.db import init_db
    from orchestrator.graph import project_graph_projection_snapshot
    from orchestrator.graph_runtime import (
        GraphController,
        GraphDispatchExecutor,
        OutboxDispatcher,
    )
    from orchestrator.workflow.graph_driver import GraphRunDriver
    from tests.integration.test_graph_run_driver import (
        AgentFactory,
        FixedClock,
        SequentialIds,
        _create_graph_run,
        _create_service,
        _events,
        _routine,
    )

    repo, captured = _repository(tmp_path)
    app = create_app(db_path=str(tmp_path / "check-graph.db"), artifact_project_root=repo)
    await init_db(app.state.engine)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    run_id = "check-denied-cleanup-api"
    sessions = app.state.session_factory
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    marker = tmp_path / "graph-child.pid"
    release = tmp_path / "graph-child-release"
    code = (
        "import os,time; from pathlib import Path; "
        f"Path({str(marker)!r}).write_text(str(os.getpid())+'\\n'+os.getcwd()); "
        f"release=Path({str(release)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    marker_quoted = shlex.quote(str(marker))
    command = (
        f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} </dev/null >/dev/null 2>&1 & "
        f"while [ ! -s {marker_quoted} ]; do sleep .01; done"
    )
    await _append_check_graph(sessions, run_id, captured, command)

    clock, ids = FixedClock(), SequentialIds()
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    denial = asyncio.Event()
    allow_signal = False

    def signal_group(pgid: int, sig: int) -> None:
        if sig != 0 and not allow_signal:
            denial.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        check_process_group_signaler=signal_group,
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    driver = GraphRunDriver(sessions, _create_service, clock=clock, id_gen=ids)

    async def read_projection(target: str) -> Any:
        return project_graph_projection_snapshot(await _events(sessions, target))

    task = asyncio.create_task(
        driver.drive_to_quiescence(
            run_id,
            controller=controller,
            dispatcher=dispatcher,
            executor=executor,
            read_projection=read_projection,
        )
    )
    try:
        await _wait_for_path(marker, task)
        async with asyncio.timeout(15):
            await denial.wait()
        pid_text, checkout_text = marker.read_text().splitlines()
        assert not task.done()
        assert _live_process(int(pid_text))
        assert Path(checkout_text).is_dir()
        response = await client.get(f"/api/runs/{run_id}/graph/nodes/check-1")
        assert response.status_code == 200
        assert response.json()["active_lease"]["state"] == "active"
        assert not any(
            event.event_type == "agent_died" for event in await _events(sessions, run_id)
        )
        allow_signal = True
        # Once a completed shell's supervisor has been released after denial,
        # the group ID is observed but no longer re-signalled. Let this exact
        # controlled child exit so the retained check can settle safely.
        release.touch()
        try:
            async with asyncio.timeout(15):
                while True:
                    recorded = await _events(sessions, run_id)
                    if any(
                        event.event_type == "output_record_accepted"
                        and event.payload.get("producer_node_id") == "check-1"
                        and event.payload.get("value", {}).get("status") == "passed"
                        for event in recorded
                    ):
                        break
                    if task.done():
                        await task
                        raise AssertionError("driver ended before the check result was accepted")
                    await asyncio.sleep(0.05)
        except TimeoutError as error:
            recorded = await _events(sessions, run_id)
            raise AssertionError(
                f"check result was not accepted; recent events: "
                f"{[(event.event_type, event.payload) for event in recorded[-8:]]}"
            ) from error
        assert not _live_process(int(pid_text))
        assert not Path(checkout_text).exists()
        assert any(
            event.event_type == "output_record_accepted"
            and event.payload.get("producer_node_id") == "check-1"
            and event.payload.get("value", {}).get("status") == "passed"
            for event in recorded
        )
        # The accepted check can be observed before the driver finishes publishing its events.
        await asyncio.wait_for(task, timeout=15)
        response = await client.get(f"/api/runs/{run_id}/graph/nodes/check-1")
        assert response.status_code == 200, response.text
        assert response.json()["active_lease"] is None
    finally:
        allow_signal = True
        release.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _release_child(marker, release)
        await client.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_git_filter_keeps_check_lease_and_checkout_owned(tmp_path: Path) -> None:
    """A detached filter child prevents an interrupted check from releasing its lease."""
    from httpx import ASGITransport, AsyncClient

    from orchestrator.api import create_app
    from orchestrator.db import init_db
    from orchestrator.graph_runtime import (
        GraphController,
        GraphDispatchExecutor,
        OutboxDispatcher,
        ProcessQuiescenceError,
        RunnerOwnedProcessRegistry,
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

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "candidate.txt").write_text("candidate\n")
    (repo / ".gitattributes").write_text("candidate.txt filter=owned-filter\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "candidate",
        ],
        cwd=repo,
        check=True,
    )
    captured = snapshot(repo, "check filter ownership")
    marker = tmp_path / "detached.pid"
    release_filter = tmp_path / "release-filter"
    release_child = tmp_path / "release-child"
    child_code = (
        "import os,time; from pathlib import Path; os.setsid(); "
        f"Path({str(marker)!r}).write_text(str(os.getpid())+'\\n'+os.getcwd()); "
        f"release=Path({str(release_child)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    script = tmp_path / "filter.sh"
    script.write_text(
        "#!/bin/sh\n"
        + shlex.join([sys.executable, "-c", child_code])
        + " </dev/null >/dev/null 2>&1 &\n"
        + f"while [ ! -s {shlex.quote(str(marker))} ]; do sleep .02; done\n"
        + f"while [ ! -e {shlex.quote(str(release_filter))} ]; do sleep .02; done\n"
        + "cat\n"
    )
    subprocess.run(["git", "config", "filter.owned-filter.clean", "cat"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "filter.owned-filter.smudge", f"/bin/sh {shlex.quote(str(script))}"],
        cwd=repo,
        check=True,
    )
    app = create_app(db_path=str(tmp_path / "filter-check.db"), artifact_project_root=repo)
    await init_db(app.state.engine)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    sessions = app.state.session_factory
    run_id = "check-filter-unconfirmed"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    await _append_check_graph(sessions, run_id, captured, "true")
    clock, ids = FixedClock(), SequentialIds()
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.2)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    checkout: Path | None = None
    try:
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "routine-snapshot"},
        )
        await dispatcher.dispatch_pending(run_id=run_id)
        async with asyncio.timeout(10):
            while not marker.exists() or not marker.read_text().strip():
                await asyncio.sleep(0.02)
        pid_text, checkout_text = marker.read_text().splitlines()
        checkout = Path(checkout_text)
        assert checkout.is_dir() and _live_process(int(pid_text))
        executor.cancel_all()
        await asyncio.sleep(0.05)
        executor.cancel_all()
        await asyncio.sleep(0.05)
        assert registry.has_run_owners(run_id) and checkout.is_dir()
        release_filter.touch()
        with pytest.raises(ProcessQuiescenceError, match="retained") as error:
            await asyncio.wait_for(executor.wait_for_all(), timeout=15)
        assert str(checkout) in str(error.value)
        assert _live_process(int(pid_text)) and checkout.is_dir()
        assert registry.has_run_owners(run_id)
        assert executor._worktree_execution_lock.locked()
        response = await client.get(f"/api/runs/{run_id}/graph/nodes/check-1")
        assert response.status_code == 200
        assert response.json()["active_lease"]["state"] == "active"
        events = await _events(sessions, run_id)
        assert not any(event.event_type == "agent_died" for event in events)
        diagnostics = await _workflow_events(sessions, run_id)
        errors = [item["payload"] for item in diagnostics if item["event_type"] == "agent_error"]
        assert errors and str(checkout) in errors[-1]["error_message"]
    finally:
        release_filter.touch()
        release_child.touch()
        executor.cancel_all()
        await asyncio.wait_for(
            asyncio.gather(*tuple(executor._running.values()), return_exceptions=True), timeout=15
        )
        await _release_child(marker, release_child)
        if checkout is None and marker.exists():
            marker_lines = marker.read_text().splitlines()
            if len(marker_lines) > 1:
                checkout = Path(marker_lines[1])
        if checkout is not None and checkout.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )
        await client.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_invalid_git_filter_stderr_retains_checkout_and_detached_child(
    tmp_path: Path,
) -> None:
    """Undecodable Git output cannot release ownership after a checkout is allocated."""
    from orchestrator.graph_runtime import ProcessQuiescenceError

    repo, _ = _repository(tmp_path)
    (repo / ".gitattributes").write_text("candidate.txt filter=invalid-output\n")
    subprocess.run(["git", "add", ".gitattributes"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "filter",
        ],
        cwd=repo,
        check=True,
    )
    captured = snapshot(repo, "invalid filter output")
    marker, release = tmp_path / "invalid-output.pid", tmp_path / "release-invalid"
    child_code = (
        "import os,time; from pathlib import Path; os.setsid(); "
        f"Path({str(marker)!r}).write_text(str(os.getpid())+'\\n'+os.getcwd()); "
        f"release=Path({str(release)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    script = tmp_path / "invalid-filter.sh"
    script.write_text(
        "#!/bin/sh\n"
        + shlex.join([sys.executable, "-c", child_code])
        + " </dev/null >/dev/null 2>&1 &\n"
        + f"while [ ! -s {shlex.quote(str(marker))} ]; do sleep .02; done\n"
        + "printf '\\377' >&2\n"
        + "cat\n"
    )
    subprocess.run(["git", "config", "filter.invalid-output.clean", "cat"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "filter.invalid-output.smudge", f"/bin/sh {shlex.quote(str(script))}"],
        cwd=repo,
        check=True,
    )
    checkout: Path | None = None
    try:
        with pytest.raises(ProcessQuiescenceError, match="retained") as error:
            await execute_check_workspace(
                _request(repo, captured, "true"), FilesystemArtifactStore(tmp_path / "artifacts")
            )
        pid_text, checkout_text = marker.read_text().splitlines()
        checkout = Path(checkout_text)
        assert str(checkout) in str(error.value)
        assert checkout.is_dir() and _live_process(int(pid_text))
    finally:
        await _release_child(marker, release)
        if checkout is None and marker.exists():
            lines = marker.read_text().splitlines()
            if len(lines) > 1:
                checkout = Path(lines[1])
        if checkout is not None and checkout.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )


@pytest.mark.asyncio
async def test_unexpected_snapshot_verification_error_retains_checkout(tmp_path: Path) -> None:
    """An unconfirmed verifier failure keeps the checkout instead of deleting it."""
    from orchestrator.graph_runtime import ProcessQuiescenceError

    repo, captured = _repository(tmp_path)
    checkout: Path | None = None

    async def boundary(operation: Callable[..., Any], *args: Any, **_kwargs: Any) -> Any:
        nonlocal checkout
        if operation.__name__ == "_verify_provisioned_check_worktree":
            checkout = Path(args[1].path)
            await asyncio.to_thread(operation, *args)
            raise RuntimeError("verification result became unavailable")
        return await asyncio.to_thread(operation, *args)

    try:
        with pytest.raises(
            ProcessQuiescenceError, match="verification result became unavailable"
        ) as error:
            await execute_check_workspace(
                _request(repo, captured, "true"),
                FilesystemArtifactStore(tmp_path / "artifacts"),
                worktree_boundary=boundary,
            )
        assert checkout is not None and checkout.is_dir()
        assert str(checkout) in str(error.value)
    finally:
        if checkout is not None and checkout.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )


@pytest.mark.asyncio
async def test_graph_check_with_a_durable_owner_survives_another_worktree_vanishing(
    tmp_path: Path,
) -> None:
    """One lost race while Git creates the owned checkout must not fence the run."""
    from orchestrator.db import create_engine, create_session_factory, init_db
    from orchestrator.graph_runtime import GraphController, GraphDispatchExecutor, OutboxDispatcher
    from tests.integration.test_graph_run_driver import (
        AgentFactory,
        FixedClock,
        SequentialIds,
        _create_graph_run,
        _events,
        _routine,
    )
    from tests.worktree_races import registered_worktrees, worktree_removed_while_git_reads_it

    repo, captured = _repository(tmp_path)
    engine = create_engine(tmp_path / "check-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "check-worktree-race"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    checkout_path = tmp_path / "checkout-path"
    await _append_check_graph(
        sessions, run_id, captured, f"pwd -P > {shlex.quote(str(checkout_path))}"
    )
    clock = FixedClock()
    controller = GraphController(sessions, clock, SequentialIds(), auto_dispatch=False)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    try:
        with worktree_removed_while_git_reads_it(
            repo, tmp_path / "other", when=lambda: True
        ) as removed:
            await controller.handle_command(
                run_id,
                await controller.current_position(run_id),
                "schedule_tick",
                {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "routine-snapshot"},
            )
            await OutboxDispatcher(sessions, executor, clock).dispatch_pending(run_id=run_id)
            await asyncio.wait_for(executor.wait_for_all(), timeout=20)

        assert removed.is_set()
        results = [
            event.payload["value"]["status"]
            for event in await _events(sessions, run_id)
            if event.event_type == "output_record_accepted"
            and event.payload.get("producer_node_id") == "check-1"
        ]
        assert results == ["passed"]
        checkout = Path(checkout_path.read_text().strip())
        assert checkout.name == "snapshot" and not checkout.parent.exists()
        assert registered_worktrees(repo) == {repo.resolve()}
        await executor.reconcile_semantic_workspaces(run_id)
    finally:
        await engine.dispose()
