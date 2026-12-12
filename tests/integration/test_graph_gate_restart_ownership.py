"""A restarted graph runtime must fence an unfinished submission-gate process."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import SqliteEventStore, create_engine, create_session_factory, init_db
from orchestrator.graph import execution_attempts_view, leases_view
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    ProcessQuiescenceError,
)
from orchestrator.graph_runtime.gate_ownership import (
    GateOwnership,
    GateOwnershipEvidence,
    ensure_gate_process_group_gone,
    latest_gate_ownership,
)
from orchestrator.graph_runtime.submission_gate import capture_submission_gate_baseline
from orchestrator.workflow import GraphSubmissionGateAudited, SignalConsumer
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _create_service,
    _events,
    _init_repo,
    _routine,
    _shared_driver,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def test_live_gate_recovery_error_does_not_expose_command() -> None:
    command = "sleep 30 # TASK_WORLD_RESTART_PRIVATE_TOKEN"
    process = await asyncio.create_subprocess_exec("/bin/sleep", "30", start_new_session=True)
    try:
        evidence = GateOwnershipEvidence(
            ownership_id="private-command",
            phase="baseline",
            state="started",
            command=command,
            command_source="node_acceptance_commands",
            timeout_seconds=1,
            workspace_root="/tmp/example",
            checkout="/tmp/example/snapshot",
            pid=process.pid,
            process_group_id=process.pid,
        )
        with pytest.raises(ProcessQuiescenceError) as error:
            ensure_gate_process_group_gone(evidence)
        assert "TASK_WORLD_RESTART_PRIVATE_TOKEN" not in str(error.value)
        assert str(process.pid) in str(error.value)
        assert "reserved" in str(error.value)
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


_DRIVER_PROCESS = """
import asyncio
import sys
from pathlib import Path
from orchestrator.db import create_engine, create_session_factory
from tests.integration.test_graph_run_driver import (
    FixedClock, GradingAgent, SequentialIds, SubmitAgent, _shared_driver,
)

async def main():
    engine = create_engine(Path(sys.argv[1]))
    sessions = create_session_factory(engine)
    driver = _shared_driver(
        sessions, repo=Path(sys.argv[2]),
        agents={'worker': SubmitAgent(), 'verifier': GradingAgent('pass')},
        dispatch_order=[], clock=FixedClock(), ids=SequentialIds(),
    )
    try:
        await driver.run(sys.argv[3])
    finally:
        await engine.dispose()

asyncio.run(main())
"""

_PRE_GATE_CRASH_PROCESS = """
import asyncio
import os
import sys
from pathlib import Path
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory
from orchestrator.graph_runtime import GraphController, GraphDispatchExecutor, seed_run
from tests.integration.test_graph_run_driver import (
    AgentFactory, FixedClock, GradingAgent, SequentialIds, SubmitAgent, _routine,
)

class StopBeforeGate:
    async def wait_if_armed(self, *, run_id, execution_id, point, observation=None):
        if point == 'pre_stage':
            os._exit(0)
    def read_status(self):
        return None

class StopBeforeRunnerPreparationReceipt(GraphDispatchExecutor):
    async def _record_runner_runtime_observation_durable(self, context, **kwargs):
        if kwargs.get('state') == 'preparing':
            os._exit(0)
        await super()._record_runner_runtime_observation_durable(context, **kwargs)

async def main():
    engine = create_engine(Path(sys.argv[1]))
    sessions = create_session_factory(engine)
    clock, ids = FixedClock(), SequentialIds()
    run_id, repo = sys.argv[3], Path(sys.argv[2])
    await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(run_id, await controller.current_position(run_id), 'accept_run')
    started = await controller.handle_command(run_id, accepted.projection_position, 'start')
    scheduled = await controller.handle_command(run_id, started.projection_position, 'schedule_tick', {'max_grants': 1})
    item = next(row for row in scheduled.outbox_items if row.kind == 'agent_dispatch')
    executor_type = StopBeforeRunnerPreparationReceipt if sys.argv[4] == 'missing-runner-receipt' else GraphDispatchExecutor
    executor = executor_type(
        sessions, controller,
        AgentFactory({'worker': SubmitAgent(), 'verifier': GradingAgent('pass')}, []),
        worktree_path=repo, artifact_store=FilesystemArtifactStore(repo.parent / 'artifacts'),
        crash_barrier=StopBeforeGate(),
    )
    await executor.dispatch(item)
    await executor.wait_for_all()
    raise RuntimeError('expected the pre-gate process exit')

asyncio.run(main())
"""


async def _wait_for_file(path: Path, process: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(30):
        while not path.is_file() or not path.read_text().strip():
            if process.returncode is not None:
                raise AssertionError(f"driver exited before the gate started: {process.returncode}")
            await asyncio.sleep(0.02)


@dataclass(frozen=True)
class _ExactProcess:
    pid: int
    create_time: float

    @classmethod
    def capture(cls, pid: int) -> _ExactProcess:
        return cls(pid, psutil.Process(pid).create_time())


async def _wait_for_exact_process_exit(process: _ExactProcess) -> None:
    while True:
        try:
            current = psutil.Process(process.pid)
            if current.create_time() != process.create_time or current.status() in {
                psutil.STATUS_ZOMBIE,
                psutil.STATUS_DEAD,
            }:
                return
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return
        except psutil.AccessDenied:
            # An uninspectable PID is not evidence of exit.
            pass
        await asyncio.sleep(0.02)


async def _wait_for_group_exit(process_group: int) -> None:
    while True:
        try:
            os.killpg(process_group, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            # This can occur transiently while the group is winding down.
            # Do not treat an inability to inspect it as evidence of exit.
            pass
        await asyncio.sleep(0.02)


async def _release_interrupted_gate(
    child: asyncio.subprocess.Process,
    release: Path,
    gate: _ExactProcess | None,
    supervisor: _ExactProcess | None,
    *,
    timeout: float = 15,
) -> None:
    """Release the gate and observe exit without signalling a reusable group."""
    release.touch()
    if child.returncode is None:
        try:
            child.kill()  # This is our unreaped, directly owned subprocess.
        except ProcessLookupError:
            pass
    await child.wait()
    try:
        async with asyncio.timeout(timeout):
            if gate is not None:
                await _wait_for_exact_process_exit(gate)
            if supervisor is not None:
                await _wait_for_exact_process_exit(supervisor)
                await _wait_for_group_exit(supervisor.pid)
    except TimeoutError as exc:
        raise AssertionError(
            "interrupted gate cleanup could not prove that its processes and group exited"
        ) from exc


async def test_interrupted_gate_cleanup_after_assertion_is_graceful(tmp_path: Path) -> None:
    release = tmp_path / "release-cleanup-gate"
    entered = tmp_path / "cleanup-gate-pid"
    gate_code = (
        "import os,sys,time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); "
        "\nwhile not Path(sys.argv[2]).exists(): time.sleep(0.02)"
    )
    supervisor_code = (
        "import subprocess,sys; sys.exit(subprocess.call([sys.executable, '-c', *sys.argv[1:]]))"
    )
    supervisor = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        supervisor_code,
        gate_code,
        str(entered),
        str(release),
        start_new_session=True,
    )
    driver = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)"
    )
    bystander = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
    )
    try:
        await _wait_for_file(entered, supervisor)
        gate_identity = _ExactProcess.capture(int(entered.read_text()))
        supervisor_identity = _ExactProcess.capture(supervisor.pid)
        with pytest.raises(AssertionError, match="intermediate failure"):
            try:
                raise AssertionError("intermediate failure")
            finally:
                await _release_interrupted_gate(driver, release, gate_identity, supervisor_identity)
        assert await supervisor.wait() == 0
        assert bystander.returncode is None
    finally:
        release.touch()
        for process in (driver, supervisor, bystander):
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


async def test_interrupted_gate_cleanup_refuses_to_claim_a_live_group(tmp_path: Path) -> None:
    driver = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)"
    )
    bystander = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
    )
    try:
        identity = _ExactProcess.capture(bystander.pid)
        with pytest.raises(AssertionError, match="could not prove"):
            await _release_interrupted_gate(
                driver, tmp_path / "release", None, identity, timeout=0.2
            )
        assert bystander.returncode is None
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_wait_for_group_exit(bystander.pid), timeout=0.2)
        assert bystander.returncode is None
    finally:
        for process in (driver, bystander):
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


async def _assert_restart_fences_gate(
    tmp_path: Path, interrupted_phase: str, *, withhold_marker: bool = False
) -> None:
    source = tmp_path / "source"
    _init_repo(source)
    entered = tmp_path / "gate-pid"
    release = tmp_path / "release"
    baseline_complete = tmp_path / "baseline-complete"
    gate_script = tmp_path / "run-gate.sh"
    gate_script.write_text(
        "#!/bin/sh\n"
        + (
            f"if [ ! -e {shlex.quote(str(baseline_complete))} ]; then "
            f"touch {shlex.quote(str(baseline_complete))}; exit 0; fi\n"
            if interrupted_phase == "submission"
            else ""
        )
        + f"printf '%s' \"$$\" > {shlex.quote(str(entered))}\n"
        + f"while [ ! -e {shlex.quote(str(release))} ]; do /bin/sleep 0.05; done\n"
    )
    config = source / ".task-world" / "config.yaml"
    config.parent.mkdir()
    config.write_text(yaml.safe_dump({"test_command": f"/bin/sh {shlex.quote(str(gate_script))}"}))
    subprocess.run(["git", "add", ".task-world/config.yaml"], cwd=source, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "gate",
        ],
        cwd=source,
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "run-worktree"
    subprocess.run(
        ["git", "worktree", "add", "-b", "run", str(worktree)],
        cwd=source,
        check=True,
        capture_output=True,
    )
    database = tmp_path / "graph.db"
    engine = create_engine(database)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = f"interrupted-{interrupted_phase}-gate"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=worktree)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _DRIVER_PROCESS,
        str(database),
        str(worktree),
        run_id,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    gate_process: _ExactProcess | None = None
    supervisor: _ExactProcess | None = None
    try:
        await _wait_for_file(entered, child)
        gate_pid = int(entered.read_text())
        process_group = os.getpgid(gate_pid)
        gate_process = _ExactProcess.capture(gate_pid)
        supervisor = _ExactProcess.capture(process_group)
        child.kill()
        await child.wait()
        assert psutil.Process(gate_process.pid).create_time() == gate_process.create_time
        events = await _events(sessions, run_id)
        execution_id = next(
            str(item.payload["execution_id"])
            for item in reversed(events)
            if item.event_type == "runner_baseline_recorded"
        )
        initial = await latest_gate_ownership(sessions, run_id=run_id, execution_id=execution_id)
        assert initial is not None
        _, gate_ownership = initial
        assert gate_ownership.phase == interrupted_phase
        assert gate_ownership.state == "started"
        assert gate_ownership.process_group_id == process_group
        assert gate_ownership.pid == process_group
        assert gate_ownership.process_create_time == supervisor.create_time
        assert gate_ownership.process_command_sha256 is not None
        assert str(gate_script) in gate_ownership.command

        controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "recovery-artifacts"),
        )
        with pytest.raises(ProcessQuiescenceError):
            await asyncio.wait_for(executor.reconcile_execution_attempts(run_id), timeout=15)
        assert psutil.Process(gate_process.pid).create_time() == gate_process.create_time
        pending = await latest_gate_ownership(sessions, run_id=run_id, execution_id=execution_id)
        assert pending is not None and pending[1].state == "started"
        assert Path(gate_ownership.workspace_root).exists()
        release.touch()
        async with asyncio.timeout(15):
            await _wait_for_exact_process_exit(gate_process)
            await _wait_for_exact_process_exit(supervisor)
            await _wait_for_group_exit(process_group)
        if withhold_marker:
            await engine.dispose()
            await _recover_gate_through_api(database, worktree, run_id, gate_ownership)
        else:
            await executor.reconcile_execution_attempts(run_id)
        settled = await latest_gate_ownership(sessions, run_id=run_id, execution_id=execution_id)
        assert settled is not None and settled[1].state == "workspace_settled"
        assert not Path(gate_ownership.workspace_root).exists()
        events = await _events(sessions, run_id)
        assert not any(item.event_type == "agent_died" for item in events)
    finally:
        try:
            await _release_interrupted_gate(child, release, gate_process, supervisor)
        finally:
            await engine.dispose()


async def test_restart_fences_an_unfinished_baseline_gate(tmp_path: Path) -> None:
    await _assert_restart_fences_gate(tmp_path, "baseline")


async def test_restart_fences_an_unfinished_submission_gate(tmp_path: Path) -> None:
    await _assert_restart_fences_gate(tmp_path, "submission")


async def test_gate_owner_must_be_proven_before_operator_can_resume_to_completion(
    tmp_path: Path,
) -> None:
    await _assert_restart_fences_gate(tmp_path, "baseline", withhold_marker=True)


class _RestartIds(SequentialIds):
    def next_id(self, prefix: str = "") -> str:
        return super().next_id(f"restart-{prefix}")


async def _recover_gate_through_api(
    database: Path, worktree: Path, run_id: str, gate: GateOwnershipEvidence
) -> None:
    """Only an original, privately retained marker can establish the missing ownership."""
    app = create_app(db_path=str(database), artifact_project_root=worktree)
    sessions = app.state.session_factory
    dispatches: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=worktree,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatches,
        clock=FixedClock(),
        ids=_RestartIds(),
    )
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=driver.run,
        graph_safe_effect_drainer=driver.quiesce_run,
    )
    url = f"/api/runs/{run_id}"
    marker = Path(gate.workspace_root) / ".task-world-workspace-owner"
    retained = marker.with_suffix(".retained")
    draft = Path(gate.checkout) / "README.md"
    before = draft.read_bytes()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            marker.rename(retained)
            try:
                assert not (await driver.run(run_id)).completed
                await consumer._process_run(run_id)
                events = await _events(sessions, run_id)
                diagnostic = ""
                for _ in range(2):
                    detail = (await client.get(url)).json()
                    assert detail["status"] == "stopping", detail
                    assert "gate workspace identity" in detail["last_error"], detail
                    diagnostic = detail["last_error"]
                    assert (await client.get(f"{url}/pending-actions")).json() == []
                assert await _events(sessions, run_id) == events
                premature = await client.post(f"{url}/resume")
                assert premature.status_code == 409, premature.text
                assert draft.read_bytes() == before
                assert dispatches == []
            finally:
                retained.rename(marker)
            await consumer._retry_blocked_graph_obligations_once()
            paused = (await client.get(url)).json()
            assert paused["status"] == "paused", paused
            assert not marker.parent.exists()
            accepted = await client.post(f"{url}/resume")
            assert accepted.status_code == 202, accepted.text
            await consumer._process_run(run_id)
            async with asyncio.timeout(60):
                while consumer.graph_driver_ownership(run_id).owned:
                    await asyncio.sleep(0.02)
            detail = (await client.get(url)).json()
            assert detail["status"] == "completed", detail
            assert dispatches == ["worker", "verifier"]
            assert f"missing owner marker for {gate.ownership_id}" in diagnostic
            async with sessions() as session:
                projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
                    run_id, persist_checkpoint=False
                )
            assert not any(
                lease.state in {"active", "suspended"} for lease in leases_view(projection).values()
            )
            assert all(
                item.state in {"recovered", "finalized"}
                for item in execution_attempts_view(projection).values()
            )
    finally:
        await consumer.stop()
        await app.state.engine.dispose()


async def test_cancel_before_supervisor_receipt_never_launches_gate_command(tmp_path: Path) -> None:
    repo = tmp_path / "barrier-repo"
    _init_repo(repo)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
    launched = tmp_path / "command-launched"
    started_receipt = asyncio.Event()
    allow_receipt = asyncio.Event()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        if evidence.state == "started":
            started_receipt.set()
            await allow_receipt.wait()
        observations.append(evidence)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="barrier-run",
            node_id="worker",
            execution_id="execution",
            lease_id="lease",
            lease_generation=1,
            base_snapshot_id="base",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": [f"touch {shlex.quote(str(launched))}"]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            ownership=GateOwnership(phase="baseline", write=write),
        )
    )
    try:
        await asyncio.wait_for(started_receipt.wait(), timeout=10)
        assert not launched.exists()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        assert not launched.exists()
        allow_receipt.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert not launched.exists()
        assert [item.state for item in observations] == [
            "workspace_preparing",
            "workspace_ready",
            "intent",
            "started",
            "process_settled",
            "workspace_cleanup",
            "workspace_settled",
        ]
    finally:
        allow_receipt.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _assert_missing_gate_receipt_policy(
    tmp_path: Path, *, configured: bool, missing_runner_receipt: bool = False
) -> None:
    repo = tmp_path / "unknown-gate-repo"
    _init_repo(repo)
    if configured:
        config = repo / ".task-world" / "config.yaml"
        config.parent.mkdir()
        config.write_text("test_command: 'true'\n")
        subprocess.run(["git", "add", ".task-world/config.yaml"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "gate",
            ],
            cwd=repo,
            check=True,
            capture_output=True,
        )
    database = tmp_path / "unknown-gate.db"
    engine = create_engine(database)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "missing-gate-receipt"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _PRE_GATE_CRASH_PROCESS,
        str(database),
        str(repo),
        run_id,
        "missing-runner-receipt" if missing_runner_receipt else "pre-stage",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert await asyncio.wait_for(child.wait(), timeout=15) == 0
        events = await _events(sessions, run_id)
        assert any(item.event_type == "runner_baseline_recorded" for item in events)
        controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "unknown-gate-artifacts"),
        )
        if configured and missing_runner_receipt:
            with pytest.raises(ProcessQuiescenceError, match="no durable gate process receipt"):
                await executor.reconcile_execution_attempts(run_id)
            assert not any(
                item.event_type == "agent_died" for item in await _events(sessions, run_id)
            )
        elif missing_runner_receipt:
            with pytest.raises(
                ProcessQuiescenceError, match="no durable runner ownership evidence"
            ):
                await executor.reconcile_execution_attempts(run_id)
            assert not any(
                item.event_type == "runner_recovery_requested"
                for item in await _events(sessions, run_id)
            )
        else:
            await executor.reconcile_execution_attempts(run_id)
            assert any(
                item.event_type == "runner_recovery_requested"
                for item in await _events(sessions, run_id)
            )
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        await engine.dispose()


async def test_missing_gate_receipt_is_not_invented_as_exit_evidence(tmp_path: Path) -> None:
    await _assert_missing_gate_receipt_policy(
        tmp_path, configured=True, missing_runner_receipt=True
    )


async def test_missing_gate_receipt_does_not_block_command_free_baseline(tmp_path: Path) -> None:
    await _assert_missing_gate_receipt_policy(tmp_path, configured=False)


async def test_known_pre_start_does_not_block_configured_gate_baseline(tmp_path: Path) -> None:
    await _assert_missing_gate_receipt_policy(tmp_path, configured=True)


async def test_missing_runner_receipt_does_not_prove_command_free_execution_stopped(
    tmp_path: Path,
) -> None:
    await _assert_missing_gate_receipt_policy(
        tmp_path, configured=False, missing_runner_receipt=True
    )


async def test_gate_cleanup_denial_is_durable_while_process_still_runs(tmp_path: Path) -> None:
    repo = tmp_path / "denied-gate-repo"
    _init_repo(repo)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
    engine = create_engine(tmp_path / "gate-audits.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    denial = asyncio.Event()
    allowed = False

    async def write(evidence: GateOwnershipEvidence) -> None:
        async with sessions() as session:
            await SqliteEventStore(session).append(
                GraphSubmissionGateAudited(
                    run_id="denied-run",
                    node_id="worker",
                    execution_id="execution",
                    phase="gate_ownership",
                    base_snapshot_id="base",
                    base_tree_sha=tree,
                    status=evidence.state,
                    report=evidence.model_dump(mode="json"),
                )
            )
            await session.commit()

    def signal_group(pgid: int, sig: int) -> None:
        if not allowed:
            denial.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="denied-run",
            node_id="worker",
            execution_id="execution",
            lease_id="lease",
            lease_generation=1,
            base_snapshot_id="base",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": ["sleep 30"],
                "acceptance_command_timeout_seconds": 0.3,
            },
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            process_group_signaler=signal_group,
            ownership=GateOwnership(phase="baseline", write=write),
        )
    )
    try:
        await asyncio.wait_for(denial.wait(), timeout=10)
        async with asyncio.timeout(10):
            while True:
                latest = await latest_gate_ownership(
                    sessions, run_id="denied-run", execution_id="execution"
                )
                if latest is not None and latest[1].state == "cleanup_denied":
                    break
                await asyncio.sleep(0.02)
        assert latest[1].reason is not None and "Operation not permitted" in latest[1].reason
        assert latest[1].pid is not None
        assert Path(latest[1].checkout).exists()
        assert not task.done()
        allowed = True
        result = await asyncio.wait_for(task, timeout=10)
        assert result.results[0].status == "timeout"
        settled = await latest_gate_ownership(
            sessions, run_id="denied-run", execution_id="execution"
        )
        assert settled is not None and settled[1].state == "workspace_settled"
    finally:
        allowed = True
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


def _install_preparation_filter(repo: Path, script: Path, contents: str) -> None:
    (repo / ".gitattributes").write_text("README.md filter=preparation\n")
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
    script.write_text(contents + "cat\n")
    subprocess.run(
        ["git", "config", "filter.preparation.smudge", f"/bin/sh {shlex.quote(str(script))}"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "config", "filter.preparation.required", "true"], cwd=repo, check=True)


async def test_cancelled_workspace_preparation_fences_detached_filter_child(tmp_path: Path) -> None:
    repo = tmp_path / "slow-preparation-repo"
    _init_repo(repo)
    entered = tmp_path / "filter-entered"
    release = tmp_path / "release-filter"
    detached_marker = tmp_path / "detached-pid"
    release_detached = tmp_path / "release-detached"
    detached_code = (
        "import os,time; os.setsid(); "
        f"open({str(detached_marker)!r},'w').write(str(os.getpid()));\n"
        f"while not os.path.exists({str(release_detached)!r}): time.sleep(0.05)"
    )
    _install_preparation_filter(
        repo,
        tmp_path / "slow-smudge.sh",
        "#!/bin/sh\n"
        + shlex.join([sys.executable, "-c", detached_code])
        + " </dev/null >/dev/null 2>&1 &\n"
        + f"while [ ! -s {shlex.quote(str(detached_marker))} ]; do /bin/sleep 0.05; done\n"
        f"touch {shlex.quote(str(entered))}\n"
        f"while [ ! -e {shlex.quote(str(release))} ]; do /bin/sleep 0.05; done\n",
    )
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="preparation-run",
            node_id="worker",
            execution_id="execution",
            lease_id="lease",
            lease_generation=1,
            base_snapshot_id="base",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": ["true"]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            ownership=GateOwnership(phase="baseline", write=write),
        )
    )
    try:
        async with asyncio.timeout(10):
            while not entered.exists():
                if task.done():
                    await task
                await asyncio.sleep(0.02)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        assert observations[-1].state == "workspace_preparing"
        release.touch()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert observations[-1].state == "workspace_preparing"
        assert observations[-1].operator_attention_required is True
        assert "quiescence is unconfirmed" in (observations[-1].reason or "")
        assert Path(observations[-1].workspace_root).exists()
        detached_pid = int(detached_marker.read_text())
        assert os.getpgid(detached_pid) == detached_pid
    finally:
        release.touch()
        release_detached.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if detached_marker.exists():
            detached_pid = int(detached_marker.read_text())
            async with asyncio.timeout(5):
                while True:
                    try:
                        detached = psutil.Process(detached_pid)
                        if detached.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                            break
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        break
                    await asyncio.sleep(0.02)
        if observations:
            root = Path(observations[-1].workspace_root)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(root / "snapshot")],
                cwd=repo,
                check=False,
                capture_output=True,
            )
            shutil.rmtree(root, ignore_errors=True)


async def test_cancel_during_workspace_ready_receipt_fences_detached_filter_child(
    tmp_path: Path,
) -> None:
    """A late cancellation cannot remove a checkout with an untracked filter child."""
    repo = tmp_path / "ready-receipt-repo"
    _init_repo(repo)
    detached_marker = tmp_path / "ready-detached-pid"
    release_detached = tmp_path / "ready-release-detached"
    detached_code = (
        "import os,time; os.setsid(); "
        f"open({str(detached_marker)!r},'w').write(str(os.getpid()));\n"
        f"while not os.path.exists({str(release_detached)!r}): time.sleep(0.05)"
    )
    _install_preparation_filter(
        repo,
        tmp_path / "ready-smudge.sh",
        "#!/bin/sh\n"
        + shlex.join([sys.executable, "-c", detached_code])
        + " </dev/null >/dev/null 2>&1 &\n"
        + f"while [ ! -s {shlex.quote(str(detached_marker))} ]; do /bin/sleep 0.05; done\n",
    )
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
    ready_pending = asyncio.Event()
    allow_receipt = asyncio.Event()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        if evidence.state == "workspace_ready":
            ready_pending.set()
            await allow_receipt.wait()
        observations.append(evidence)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="ready-receipt-run",
            node_id="worker",
            execution_id="execution",
            lease_id="lease",
            lease_generation=1,
            base_snapshot_id="base",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": ["true"]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            ownership=GateOwnership(phase="baseline", write=write),
        )
    )
    try:
        await asyncio.wait_for(ready_pending.wait(), timeout=10)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        allow_receipt.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert observations[-1].state == "workspace_preparing"
        assert observations[-1].operator_attention_required is True
        assert "quiescence is unconfirmed" in (observations[-1].reason or "")
        assert Path(observations[-1].workspace_root).exists()
        detached_pid = int(detached_marker.read_text())
        assert os.getpgid(detached_pid) == detached_pid
    finally:
        allow_receipt.set()
        release_detached.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if detached_marker.exists():
            detached_pid = int(detached_marker.read_text())
            async with asyncio.timeout(5):
                while True:
                    try:
                        detached = psutil.Process(detached_pid)
                        if detached.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                            break
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        break
                    await asyncio.sleep(0.02)
        if observations:
            root = Path(observations[-1].workspace_root)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(root / "snapshot")],
                cwd=repo,
                check=False,
                capture_output=True,
            )
            shutil.rmtree(root, ignore_errors=True)
