from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import execution_attempts_view
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    RunnerOwnedProcessRegistry,
    seed_run,
)
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessState,
    observe_runner_process,
    quiesce_observed_runner_process,
    read_runner_process_identity,
    signal_exact_runner_process,
)
from orchestrator.runners import (
    AgentRunnerInfo,
    ExecutionResult,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    RunnerRuntimeObservationCapability,
)
from orchestrator.runners.types import (
    AgentMetadataCallback,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    GradeCallback,
    LogLineCallback,
    SubmitCallback,
)


pytestmark = pytest.mark.e2e


class FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now


class SequentialIds:
    def __init__(self) -> None:
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


class AgentFactory:
    def __init__(self, runner: HostProcessSubmitRunner) -> None:
        self._runner = runner

    def create_runner(self, context: GraphDispatchContext) -> HostProcessSubmitRunner:
        del context
        return self._runner


class HostProcessSubmitRunner:
    def __init__(self, runner_type: AgentRunnerType = AgentRunnerType.CLI_SUBPROCESS) -> None:
        self._runner_type = runner_type
        self.process: asyncio.subprocess.Process | None = None
        self.execution_id: str | None = None
        self.close_request_id: str | None = None
        self.returned_success = False
        self.execute_started = False

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=self._runner_type,
            name="disposable-host-process",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process", reason="test-owned disposable subprocess"
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_escalation
        self.execute_started = True
        self.execution_id = context.execution_id
        self.process = await asyncio.create_subprocess_exec("/bin/sleep", "60")
        try:
            assert on_agent_metadata is not None
            await on_agent_metadata({"pid": self.process.pid})
            await on_submit()
            await self.process.wait()
            self.returned_success = True
            return ExecutionResult(
                success=True,
                completion_cause="terminal_answer_completed",
                completion_close_request_id=self.close_request_id,
            )
        finally:
            if self.process.returncode is None:
                self.process.kill()
            await self.process.wait()

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        assert self.process is not None
        self.close_request_id = request.close_request_id
        self.process.terminate()
        await self.process.wait()
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="test-host-process",
            disposition="stop_sent",
        )

    async def cancel(self) -> None:
        if self.process is not None and self.process.returncode is None:
            self.process.kill()
            await self.process.wait()


class InProcessSubmitRunner(HostProcessSubmitRunner):
    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="scripted-in-process-submit",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="test runner has no work outside its awaited execute call",
            ),
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="test-in-process-runner",
            disposition="stop_sent",
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self.execute_started = True
        self.execution_id = context.execution_id
        await on_submit()
        self.returned_success = True
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )


class DetachedWriterHostRunner(HostProcessSubmitRunner):
    def __init__(self, writer_pid_path: Path, marker: Path) -> None:
        super().__init__()
        self.writer_pid_path = writer_pid_path
        self.marker = marker

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_escalation
        self.execute_started = True
        self.execution_id = context.execution_id
        writer_code = (
            "import os,pathlib,sys,time\n"
            "if os.fork(): os._exit(0)\n"
            "os.setsid()\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "p=pathlib.Path(sys.argv[2])\n"
            "while True:\n p.open('a', encoding='utf-8').write('write\\n'); time.sleep(.01)\n"
        )
        root_code = (
            "import subprocess,sys,time\n"
            "subprocess.run([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]], "
            "check=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
            "stderr=subprocess.DEVNULL)\n"
            "while True: time.sleep(.1)\n"
        )
        self.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            root_code,
            writer_code,
            str(self.writer_pid_path),
            str(self.marker),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            assert on_agent_metadata is not None
            await on_agent_metadata({"pid": self.process.pid})
            async with asyncio.timeout(3):
                while not self.writer_pid_path.exists() or not self.marker.exists():
                    await asyncio.sleep(0.01)
            await on_submit()
            await self.process.wait()
            self.returned_success = True
            return ExecutionResult(
                success=True,
                completion_cause="terminal_answer_completed",
                completion_close_request_id=self.close_request_id,
            )
        finally:
            if self.process.returncode is None:
                self.process.kill()
            await self.process.wait()


class SuccessorAgentFactory:
    def __init__(
        self,
        first: DetachedWriterHostRunner,
        successor: InProcessSubmitRunner,
    ) -> None:
        self.first = first
        self.successor = successor

    def create_runner(self, context: GraphDispatchContext) -> HostProcessSubmitRunner:
        return self.first if context.node_kind == "worker" else self.successor


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "process-authority-regression",
            "name": "Process authority regression",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task",
                            "task_context": "Submit the candidate.",
                            "requirements": [{"id": "req-1", "desc": "Candidate exists."}],
                        }
                    ],
                }
            ],
        }
    )


async def _start_worker(
    controller: GraphController,
    dispatcher: OutboxDispatcher,
    executor: GraphDispatchExecutor,
    run_id: str,
) -> None:
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    await dispatcher.dispatch_pending()
    await executor.wait_for_all()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_unsupported_host_process_starts_neither_writer_nor_successor(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# disposable test repository\n")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    engine = create_engine(tmp_path / "detached-successor.db")
    writer_pid_path = tmp_path / "writer.pid"
    marker = repo / "detached-writer.txt"
    first = DetachedWriterHostRunner(writer_pid_path, marker)
    successor = InProcessSubmitRunner()
    run_id = "detached-successor"
    writer_identity = None
    try:
        await init_db(engine)
        sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
        clock = FixedClock()
        ids = SequentialIds()
        await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        accepted = await controller.handle_command(
            run_id, await controller.current_position(run_id), "accept_run"
        )
        await controller.handle_command(run_id, accepted.projection_position, "start")
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            SuccessorAgentFactory(first, successor),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            process_registry=RunnerOwnedProcessRegistry(),
            utcnow=clock.now,
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await _start_worker(controller, dispatcher, executor, run_id)
        await _start_worker(controller, dispatcher, executor, run_id)
        assert not first.execute_started
        assert not successor.execute_started
        assert not writer_pid_path.exists()
    finally:
        if writer_pid_path.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_path.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        await first.cancel()
        await engine.dispose()


@pytest.mark.asyncio
async def test_detached_reparented_writer_is_outside_observed_runner_resources(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "detached-writer.txt"
    writer_pid_path = tmp_path / "writer.pid"
    ready = tmp_path / "writer-ready"
    writer_code = (
        "import os,pathlib,sys,time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "f=open(sys.argv[2],'a',buffering=1)\n"
        "while True:\n f.write('write\\n'); time.sleep(.02)\n"
    )
    intermediary_code = (
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]], "
        "start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
        "stderr=subprocess.DEVNULL)"
    )
    root_code = (
        "import pathlib,subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]]); "
        "p.wait(); pathlib.Path(sys.argv[5]).write_text('ready')\n"
        "while True: time.sleep(.1)\n"
    )
    root = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        root_code,
        intermediary_code,
        writer_code,
        str(writer_pid_path),
        str(marker),
        str(ready),
    )
    root_identity = read_runner_process_identity(root.pid)
    writer_identity = None
    try:
        assert root_identity is not None
        async with asyncio.timeout(5):
            while not ready.exists() or not writer_pid_path.exists() or not marker.exists():
                await asyncio.sleep(0.01)
        writer_identity = read_runner_process_identity(int(writer_pid_path.read_text()))
        assert writer_identity is not None

        try:
            await quiesce_observed_runner_process(root_identity, terminate_timeout_seconds=0.5)
        except ProcessQuiescenceError:
            # A racing descendant can make the observed-resource scan inconclusive.
            pass
        assert observe_runner_process(writer_identity) is RunnerProcessState.ALIVE

        if root.returncode is None:
            root.kill()
        await root.wait()
        before = marker.stat().st_size
        await asyncio.sleep(0.15)
        after = marker.stat().st_size
        assert after > before
    finally:
        if writer_identity is None and writer_pid_path.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_path.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        if root.returncode is None:
            root.kill()
        await root.wait()


async def _assert_uncontained_host_runner_rejected_before_spawn(
    tmp_path: Path,
    runner_type: AgentRunnerType,
) -> None:
    # A root PID does not contain descendants that escape before its exit.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# disposable test repository\n")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    engine = create_engine(tmp_path / "authority.db")
    runner = HostProcessSubmitRunner(runner_type)
    run_id = "host-normal-completion"
    owners = RunnerOwnedProcessRegistry()
    try:
        await init_db(engine)
        sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
        clock = FixedClock()
        ids = SequentialIds()
        await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        accepted = await controller.handle_command(
            run_id, await controller.current_position(run_id), "accept_run"
        )
        await controller.handle_command(run_id, accepted.projection_position, "start")
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory(runner),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            process_registry=owners,
            utcnow=clock.now,
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await _start_worker(controller, dispatcher, executor, run_id)

        projection = await controller.read_projection(run_id)
        attempts = execution_attempts_view(projection)
        assert not runner.execute_started
        assert not runner.returned_success
        assert runner.process is None
        assert all(attempt.state != "finalized" for attempt in attempts.values())
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        event_types = [event.event_type for event in events]
        assert "runner_completion_witnessed" not in event_types
        assert "runner_execution_finalized" not in event_types
        assert any(
            event.event_type == "agent_died"
            and "OS-enforced containment" in str(event.payload.get("reason", ""))
            for event in events
        )
        assert owners.run_owner_count(run_id) == 0
    finally:
        await runner.cancel()
        await engine.dispose()


@pytest.mark.asyncio
async def test_cli_host_runner_is_rejected_before_spawn(tmp_path: Path) -> None:
    await _assert_uncontained_host_runner_rejected_before_spawn(
        tmp_path, AgentRunnerType.CLI_SUBPROCESS
    )


@pytest.mark.asyncio
async def test_codex_labeled_host_runner_is_rejected_before_spawn(
    tmp_path: Path,
) -> None:
    await _assert_uncontained_host_runner_rejected_before_spawn(
        tmp_path, AgentRunnerType.CODEX_SERVER
    )


@pytest.mark.asyncio
async def test_in_process_runner_can_stage_close_witness_and_finalize(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# disposable test repository\n")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    engine = create_engine(tmp_path / "in-process-authority.db")
    runner = InProcessSubmitRunner()
    run_id = "in-process-successful-completion"
    owners = RunnerOwnedProcessRegistry()
    try:
        await init_db(engine)
        sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
        clock = FixedClock()
        ids = SequentialIds()
        await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        accepted = await controller.handle_command(
            run_id, await controller.current_position(run_id), "accept_run"
        )
        await controller.handle_command(run_id, accepted.projection_position, "start")
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory(runner),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "in-process-artifacts"),
            process_registry=owners,
            utcnow=clock.now,
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await _start_worker(controller, dispatcher, executor, run_id)

        attempts = execution_attempts_view(await controller.read_projection(run_id))
        assert runner.execute_started and runner.returned_success
        assert len(attempts) == 1
        assert next(iter(attempts.values())).state == "finalized"
        assert owners.run_owner_count(run_id) == 0
    finally:
        await runner.cancel()
        await engine.dispose()
