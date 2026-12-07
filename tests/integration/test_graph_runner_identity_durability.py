"""Unbudgeted host runners require truthful, durable process observations."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest
from sqlalchemy import event, text

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import (
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    ProcessQuiescenceError,
)
from orchestrator.runners import CodexServerAgent
from orchestrator.runners.types import ExecutionContext, SubmissionAcknowledgement
from orchestrator.workflow import GraphRunnerRuntimeObserved
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _events,
    _init_repo,
    _routine,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]

_DRIVER = """
import asyncio, sys
from pathlib import Path
from sqlalchemy import event
from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory
from orchestrator.runners.types import AgentRunnerInfo, RunnerRuntimeObservationCapability, ExecutionResult
from tests.integration.test_graph_run_driver import FixedClock, GradingAgent, SequentialIds, SubmitAgent, _shared_driver

async def main():
    database, repo, run, ready, start, pid_file, returned = sys.argv[1:]
    engine = create_engine(Path(database))
    def timeout(connection, _record):
        cursor = connection.cursor(); cursor.execute('PRAGMA busy_timeout=20'); cursor.close()
    event.listen(engine.sync_engine, 'connect', timeout)
    sessions = create_session_factory(engine)
    class RealHostRunner(SubmitAgent):
        @property
        def info(self):
            return AgentRunnerInfo(agent_runner_type=AgentRunnerType.CODEX_SERVER,
                name='real-host-witness', runtime_observation=RunnerRuntimeObservationCapability(
                    mode='host_process', reason='real subprocess reported through metadata callback'))
        async def execute(self, context, checklist, submit, on_output=None, on_grade=None,
                          on_agent_metadata=None, on_escalation=None):
            Path(ready).touch()
            while not Path(start).exists(): await asyncio.sleep(0.01)
            proc = await asyncio.create_subprocess_exec('/bin/sleep', '60', start_new_session=True)
            Path(pid_file).write_text(str(proc.pid))
            assert on_agent_metadata is not None
            await on_agent_metadata({'pid': proc.pid})
            Path(returned).touch()
            await proc.wait()
            return ExecutionResult(success=False)
    driver = _shared_driver(sessions, repo=Path(repo),
        agents={'worker':RealHostRunner(),'verifier':GradingAgent('pass')},
        dispatch_order=[], clock=FixedClock(), ids=SequentialIds())
    try: await driver.run(run)
    finally: await engine.dispose()
asyncio.run(main())
"""


async def _wait_file(path: Path, driver: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(25):
        while not path.exists():
            if driver.returncode is not None:
                raise AssertionError(f"driver exited before {path.name}: {driver.returncode}")
            await asyncio.sleep(0.02)


async def _assert_unbudgeted_host_process_receipt_survives_sqlite_contention_and_restart(
    tmp_path: Path, release_before_crash: bool
) -> None:
    """A replacement driver must not restore a tree while its old writer lives."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")

    def short_busy_timeout(connection: Any, _record: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", short_busy_timeout)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = f"runner-receipt-{release_before_crash}"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    ready, start, pid_file, returned = (
        tmp_path / name for name in ("ready", "start", "pid", "returned")
    )
    driver = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _DRIVER,
        str(tmp_path / "graph.db"),
        str(repo),
        run_id,
        str(ready),
        str(start),
        str(pid_file),
        str(returned),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    writer = sessions()
    held = False
    owned: psutil.Process | None = None
    try:
        await _wait_file(ready, driver)
        await writer.execute(text("BEGIN IMMEDIATE"))
        held = True
        start.touch()
        await _wait_file(pid_file, driver)
        owned = psutil.Process(int(pid_file.read_text()))
        created = owned.create_time()
        # Default event-store retries are exhausted after about 5 seconds.
        # Metadata delivery must still be pending until the receipt is durable.
        await asyncio.sleep(7)
        assert not returned.exists(), "host PID delivery returned before its durable receipt"
        assert owned.is_running() and owned.create_time() == created
        if release_before_crash:
            await writer.rollback()
            held = False
            await _wait_file(returned, driver)
        driver.kill()
        await driver.wait()
        if held:
            await writer.rollback()
            held = False
        await writer.close()

        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        observations = [
            json.loads(item.payload) if isinstance(item.payload, str) else item.payload
            for item in stored
            if item.event_type == "graph_runner_runtime_observed"
        ]
        assert [row["state"] for row in observations[:2]] == ["preparing", "not_yet_reported"]
        assert all(row["capability_mode"] == "host_process" for row in observations)
        assert all(row["state"] != "non_process_owning" for row in observations)

        class RestartIds(SequentialIds):
            def __init__(self) -> None:
                self._next = 100_000

        controller = GraphController(sessions, FixedClock(), RestartIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "recovery-artifacts"),
        )
        if release_before_crash:
            assert observations[-1]["state"] == "exact_identity_available"
            assert observations[-1]["pid"] == owned.pid
            await asyncio.wait_for(executor.reconcile_execution_attempts(run_id), 15)
            assert not owned.is_running() or owned.status() == psutil.STATUS_ZOMBIE
            assert any(
                item.event_type == "runner_recovery_requested"
                for item in await _events(sessions, run_id)
            )
        else:
            with pytest.raises(ProcessQuiescenceError, match="incomplete runner process identity"):
                await asyncio.wait_for(executor.reconcile_execution_attempts(run_id), 15)
            assert owned.is_running() and owned.create_time() == created
            assert not any(
                item.event_type == "runner_recovery_requested"
                for item in await _events(sessions, run_id)
            )
    finally:
        if held:
            await writer.rollback()
        await writer.close()
        if driver.returncode is None:
            driver.kill()
            await driver.wait()
        if owned is not None:
            try:
                owned.kill()
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
        await engine.dispose()


async def test_restart_refuses_unreported_host_process_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_unbudgeted_host_process_receipt_survives_sqlite_contention_and_restart(
        tmp_path, False
    )


async def test_restart_stops_durably_reported_host_process_after_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_unbudgeted_host_process_receipt_survives_sqlite_contention_and_restart(
        tmp_path, True
    )


async def test_restart_refuses_old_untyped_non_process_claim(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "old-untyped-non-process"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    ready, start, pid_file, returned = (
        tmp_path / name for name in ("ready", "start", "pid", "returned")
    )
    driver = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _DRIVER,
        str(tmp_path / "graph.db"),
        str(repo),
        run_id,
        str(ready),
        str(start),
        str(pid_file),
        str(returned),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_file(ready, driver)
        baseline = next(
            item
            for item in await _events(sessions, run_id)
            if item.event_type == "runner_baseline_recorded"
        )
        payload = baseline.payload
        async with sessions() as session:
            await create_wired_event_store_v2(session).append(
                GraphRunnerRuntimeObserved(
                    run_id=run_id,
                    node_id=payload["node_id"],
                    execution_id=payload["execution_id"],
                    lease_id=payload["lease_id"],
                    lease_generation=payload["lease_generation"],
                    runner_type="codex_server",
                    state="non_process_owning",
                    reason="old ambiguous runtime observation",
                )
            )
            await session.commit()
        driver.kill()
        await driver.wait()
        controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        with pytest.raises(ProcessQuiescenceError, match="unverified non-process ownership"):
            await executor.reconcile_execution_attempts(run_id)
        assert not any(
            item.event_type == "runner_recovery_requested"
            for item in await _events(sessions, run_id)
        )
    finally:
        if driver.returncode is None:
            driver.kill()
            await driver.wait()
        await engine.dispose()


_NON_PROCESS_DRIVER = """
import asyncio, sys
from pathlib import Path
from orchestrator.db import create_engine, create_session_factory
from tests.integration.test_graph_run_driver import FixedClock, GradingAgent, SequentialIds, SubmitAgent, _shared_driver

async def main():
    database, repo, run, ready = sys.argv[1:]
    engine = create_engine(Path(database)); sessions = create_session_factory(engine)
    class HoldingInProcess(SubmitAgent):
        async def execute(self, context, checklist, submit, **kwargs):
            Path(ready).touch()
            await asyncio.Event().wait()
    driver = _shared_driver(sessions, repo=Path(repo),
        agents={'worker':HoldingInProcess(),'verifier':GradingAgent('pass')},
        dispatch_order=[], clock=FixedClock(), ids=SequentialIds())
    try: await driver.run(run)
    finally: await engine.dispose()
asyncio.run(main())
"""


async def test_restart_recovers_a_declared_non_process_runner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "declared-in-process"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    ready = tmp_path / "ready"
    driver = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _NON_PROCESS_DRIVER,
        str(tmp_path / "graph.db"),
        str(repo),
        run_id,
        str(ready),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_file(ready, driver)
        driver.kill()
        await driver.wait()
        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        observations = [
            json.loads(item.payload) if isinstance(item.payload, str) else item.payload
            for item in stored
            if item.event_type == "graph_runner_runtime_observed"
        ]
        assert observations[-1]["state"] == "non_process_owning"
        assert observations[-1]["capability_mode"] == "non_process_owning"

        class RestartIds(SequentialIds):
            def __init__(self) -> None:
                self._next = 100_000

        controller = GraphController(sessions, FixedClock(), RestartIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        await executor.reconcile_execution_attempts(run_id)
        assert any(
            item.event_type == "runner_recovery_requested"
            for item in await _events(sessions, run_id)
        )
    finally:
        if driver.returncode is None:
            driver.kill()
            await driver.wait()
        await engine.dispose()


async def _assert_codex_spawn_admission_joins_process(tmp_path: Path, *, cancel: bool) -> None:
    spawned: list[asyncio.subprocess.Process] = []
    codex_homes: list[Path] = []
    entered = asyncio.Event()

    async def spawn_real_process(*_argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        codex_homes.append(Path(kwargs["env"]["CODEX_HOME"]))
        process = await asyncio.create_subprocess_exec(
            "/bin/sleep",
            "60",
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
        )
        spawned.append(process)
        return process

    async def reject_metadata(_metadata: dict[str, Any]) -> None:
        entered.set()
        if cancel:
            await asyncio.Event().wait()
        raise ValueError("metadata receipt refused")

    context = ExecutionContext(
        run_id="run", task_id="task", working_dir=str(tmp_path), prompt="test", requirements=[]
    )
    agent = CodexServerAgent(subprocess_factory=spawn_real_process, codex_home_source=tmp_path)
    task = asyncio.create_task(agent._spawn_transport(context, reject_metadata))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else ValueError):
            await asyncio.wait_for(task, 10)
        assert spawned[0].returncode is not None, "app-server root survived rejected metadata"
        assert not codex_homes[0].exists(), "isolated Codex home survived rejected metadata"
    finally:
        if spawned and spawned[0].returncode is None:
            spawned[0].kill()
            await spawned[0].wait()
        if codex_homes:
            shutil.rmtree(codex_homes[0], ignore_errors=True)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_codex_joins_spawned_process_when_metadata_receipt_fails(tmp_path: Path) -> None:
    await _assert_codex_spawn_admission_joins_process(tmp_path, cancel=False)


async def test_codex_joins_spawned_process_when_metadata_receipt_is_cancelled(
    tmp_path: Path,
) -> None:
    await _assert_codex_spawn_admission_joins_process(tmp_path, cancel=True)


async def test_codex_joins_process_when_cancelled_during_spawn(tmp_path: Path) -> None:
    spawned: list[asyncio.subprocess.Process] = []
    codex_homes: list[Path] = []
    created = asyncio.Event()
    release = asyncio.Event()

    async def delayed_real_spawn(*_argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        codex_homes.append(Path(kwargs["env"]["CODEX_HOME"]))
        process = await asyncio.create_subprocess_exec(
            "/bin/sleep",
            "60",
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
        )
        spawned.append(process)
        created.set()
        await release.wait()
        return process

    context = ExecutionContext(
        run_id="run", task_id="task", working_dir=str(tmp_path), prompt="test", requirements=[]
    )
    agent = CodexServerAgent(subprocess_factory=delayed_real_spawn, codex_home_source=tmp_path)
    task = asyncio.create_task(agent._spawn_transport(context, None))
    try:
        await asyncio.wait_for(created.wait(), 10)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "spawn owner abandoned a process still being created"
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert spawned[0].returncode is not None
        assert not codex_homes[0].exists()
    finally:
        release.set()
        if spawned and spawned[0].returncode is None:
            spawned[0].kill()
            await spawned[0].wait()
        if codex_homes:
            shutil.rmtree(codex_homes[0], ignore_errors=True)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_unbudgeted_codex_server_completes_with_durable_host_identity(
    tmp_path: Path,
) -> None:
    """The real Codex adapter still completes when no execution budget is configured."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "unbudgeted-codex"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    script = tmp_path / "app_server.py"
    script.write_text(
        "import json,sys\n"
        "def send(value): print(json.dumps(value),flush=True)\n"
        "for line in sys.stdin:\n"
        " request=json.loads(line); method=request.get('method'); ident=request.get('id')\n"
        " if method=='initialize': send({'id':ident,'result':{'userAgent':'identity-probe'}})\n"
        " elif method=='thread/start': send({'id':ident,'result':{'thread':{'id':'thread-probe'}}})\n"
        " elif method=='turn/start':\n"
        "  send({'id':ident,'result':{'turn':{'id':'turn-probe','status':'inProgress'}}})\n"
        "  send({'id':100,'method':'item/tool/call','params':{'tool':'submit','arguments':{}}})\n"
        " elif ident==100 and 'result' in request:\n"
        "  send({'method':'turn/completed','params':{'threadId':'thread-probe','turn':{'id':'turn-probe','status':'completed'}}})\n",
        encoding="utf-8",
    )
    processes: list[asyncio.subprocess.Process] = []

    async def spawn(*_argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(sys.executable, str(script), **kwargs)
        processes.append(process)
        return process

    submitted = asyncio.Event()

    async def checklist(*_args: Any) -> None:
        pass

    async def submit(*_args: Any) -> SubmissionAcknowledgement:
        submitted.set()
        return SubmissionAcknowledgement(disposition="durably_staged", message="staged")

    async def output(_lines: list[str]) -> None:
        pass

    runner = CodexServerAgent(subprocess_factory=spawn, codex_home_source=tmp_path)
    controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": runner, "verifier": GradingAgent("pass")}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    context = GraphDispatchContext(
        run_id=run_id,
        node_id="worker",
        node_kind="worker",
        node_payload={},
        requirements=[],
        worktree_path=str(repo),
        lease_id="lease",
        lease_generation=1,
        execution_id="exec",
        base_snapshot_id="base",
        dispatch_event_id="dispatch",
    )
    try:
        result = await asyncio.wait_for(
            executor._execute_runner_with_health(
                context,
                runner,
                ExecutionContext(
                    run_id=run_id,
                    task_id="task",
                    working_dir=str(repo),
                    prompt="No model is called",
                    requirements=[],
                ),
                checklist,
                submit,
                on_output=output,
                on_grade=None,
                cancellation=None,
            ),
            20,
        )
        assert result.success
        assert submitted.is_set()
        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        observations = [
            json.loads(item.payload) if isinstance(item.payload, str) else item.payload
            for item in stored
            if item.event_type == "graph_runner_runtime_observed"
        ]
        assert [item["state"] for item in observations] == [
            "not_yet_reported",
            "exact_identity_available",
            "exited",
        ]
        assert all(item["capability_mode"] == "host_process" for item in observations)
        assert observations[1]["pid"] == processes[0].pid
        assert processes[0].returncode is not None
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        await engine.dispose()
