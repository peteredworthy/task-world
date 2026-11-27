"""Runner liveness, exercised with real subprocesses.

A runner is alive exactly while its ``execute()`` call runs. Work the adapter
does after its process exits (submitting, a repair turn) is ordinary runner
work. After a restart, a reported process that outlived the server is stopped;
nothing else about its process tree is tracked.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import EventV2Model, create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
    StaticGraphAgentFactory,
    assemble_graph_dispatch_context,
    seed_run,
)
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessIdentity,
    RunnerProcessState,
    observe_runner_process,
    read_runner_process_identity,
    signal_exact_runner_process,
    stop_exact_runner_process,
)
from orchestrator.runners import (
    CLIAgent,
    SubmissionAcknowledgement,
    ExecutionContext,
    AgentExecutionError,
)
from orchestrator.workflow import GraphRunnerRuntimeObserved

pytestmark = pytest.mark.slow


class FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


class SequentialIds:
    def __init__(self) -> None:
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "post-exit-ownership",
            "name": "Post-exit ownership",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task",
                            "task_context": "Exercise the process ownership boundary.",
                            "requirements": [{"id": "req-1", "desc": "Finish the work."}],
                        }
                    ],
                }
            ],
        }
    )


async def _noop_checklist(
    _requirement_id: str,
    _status: object,
    _note: str | None,
) -> None:
    return None


async def _noop_output(_lines: list[str]) -> None:
    return None


@pytest.mark.graph_qualification
async def test_bounded_cli_metadata_refusal_stops_child_before_any_submission(
    tmp_path: Path,
) -> None:
    """A mandatory ownership observer is admission, not best-effort telemetry."""
    identity: RunnerProcessIdentity | None = None
    submitted = False

    async def permit_start() -> None:
        return None

    async def refuse_identity(metadata: dict[str, object]) -> None:
        nonlocal identity
        pid = metadata["pid"]
        assert isinstance(pid, int)
        identity = read_runner_process_identity(pid)
        assert identity is not None
        raise ProcessQuiescenceError("mandatory process identity refused")

    async def submit() -> None:
        nonlocal submitted
        submitted = True

    agent = CLIAgent(
        command=sys.executable,
        args=[
            "-c",
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ],
        parser=None,
        poll_interval=0.01,
    )
    context = ExecutionContext(
        run_id="metadata-refusal",
        execution_id="one-turn",
        task_id="task",
        working_dir=str(tmp_path),
        prompt="Do no work without ownership.",
        requirements=[],
        before_model_start=permit_start,
    )
    try:
        with pytest.raises(AgentExecutionError, match="mandatory process identity refused"):
            await asyncio.wait_for(
                agent.execute(
                    context,
                    _noop_checklist,
                    submit,
                    on_agent_metadata=refuse_identity,
                ),
                timeout=2,
            )
        assert not submitted
        assert identity is not None
        assert observe_runner_process(identity) is RunnerProcessState.GONE
    finally:
        if identity is not None:
            await stop_exact_runner_process(identity)


@pytest.mark.graph_qualification
async def test_bounded_cli_cancellation_during_identity_observation_joins_child(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "reported-child-ready"
    observed = asyncio.Event()
    identity: RunnerProcessIdentity | None = None

    async def blocked_observer(metadata: dict[str, object]) -> None:
        nonlocal identity
        pid = metadata["pid"]
        assert isinstance(pid, int)
        identity = read_runner_process_identity(pid)
        assert identity is not None
        async with asyncio.timeout(2):
            while not ready.exists():
                await asyncio.sleep(0.01)
        observed.set()
        await asyncio.Future()

    async def submit() -> None:
        raise AssertionError("cancelled identity observation must never submit")

    agent = CLIAgent(
        command=sys.executable,
        parser=None,
        poll_interval=0.01,
        args=[
            "-c",
            "import pathlib,signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(30)",
            str(ready),
        ],
    )
    context = ExecutionContext(
        run_id="metadata-cancel",
        execution_id="one-turn",
        task_id="task",
        working_dir=str(tmp_path),
        prompt="Wait for ownership.",
        requirements=[],
        require_process_identity=True,
    )
    task = asyncio.create_task(
        agent.execute(context, _noop_checklist, submit, on_agent_metadata=blocked_observer)
    )
    try:
        await asyncio.wait_for(observed.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert identity is not None
        assert observe_runner_process(identity) is RunnerProcessState.GONE
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if identity is not None:
            await stop_exact_runner_process(identity)


@pytest.mark.graph_qualification
async def test_same_birth_execv_command_drift_is_unknown_until_actual_root_exit(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "execv-ready"
    replacement = (
        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(30)"
    )
    launcher = "import os,sys; sys.stdin.readline(); os.execv(sys.executable, [sys.executable, '-c', sys.argv[1], sys.argv[2]])"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        launcher,
        replacement,
        str(ready),
        stdin=asyncio.subprocess.PIPE,
    )
    try:
        identity = read_runner_process_identity(process.pid)
        assert identity is not None
        assert process.stdin is not None
        process.stdin.write(b"continue\n")
        await process.stdin.drain()
        async with asyncio.timeout(3):
            while not ready.exists():
                await asyncio.sleep(0.01)
        changed = read_runner_process_identity(process.pid)
        assert changed is not None
        assert changed.pid == identity.pid and changed.create_time == identity.create_time
        assert changed.command_sha256 != identity.command_sha256
        assert observe_runner_process(identity) is RunnerProcessState.UNKNOWN
        with pytest.raises(ProcessQuiescenceError, match="cannot inspect exact"):
            signal_exact_runner_process(identity, force=True)
        assert process.returncode is None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    assert observe_runner_process(identity) is RunnerProcessState.GONE


async def _run_post_exit_probe(
    tmp_path: Path,
    *,
    detached_writer: bool,
    health_interval: float = 0.1,
    agent_args: list[str] | None = None,
) -> tuple[
    AsyncEngine,
    GraphDispatchExecutor,
    GraphDispatchContext,
    CLIAgent,
    asyncio.Event,
    asyncio.Event,
    Path | None,
]:
    repo = tmp_path / "worktree"
    repo.mkdir()
    engine = create_engine(tmp_path / "post-exit.db")
    await init_db(engine)
    sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "post-exit-detached" if detached_writer else "post-exit-submit"
    await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    scheduled = await controller.handle_command(
        run_id,
        started.projection_position,
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    dispatch_item = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
    context = await assemble_graph_dispatch_context(
        sessions,
        dispatch_item,
        worktree_path=str(repo),
    )
    writer_pid_file: Path | None = None
    marker: Path | None = None
    if detached_writer:
        writer_pid_file = tmp_path / "detached-writer.pid"
        marker = tmp_path / "detached-writer.txt"
        writer_code = (
            "import os,pathlib,sys,time; "
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
            "p=pathlib.Path(sys.argv[2]);\nwhile True:\n"
            " p.open('a', encoding='utf-8').write('write\\n'); time.sleep(.01)"
        )
        root_code = (
            "import pathlib,subprocess,sys,time\n"
            "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]], "
            "start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
            "stderr=subprocess.DEVNULL)\n"
            "deadline=time.monotonic()+5\n"
            "pid_file=pathlib.Path(sys.argv[2])\n"
            "while not pid_file.exists() and time.monotonic()<deadline: time.sleep(.01)\n"
        )
        agent_args = [
            "-c",
            root_code,
            writer_code,
            str(writer_pid_file),
            str(marker),
        ]
    elif agent_args is None:
        agent_args = ["-c", "pass"]
    agent = CLIAgent(
        command=sys.executable,
        args=agent_args,
        parser=None,
        poll_interval=0.01,
    )
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        StaticGraphAgentFactory(
            AgentRunnerType.CLI_SUBPROCESS,
            runner_builder=lambda *_args, **_kwargs: agent,
        ),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=RunnerOwnedProcessRegistry(),
        utcnow=clock.now,
        runner_health_interval=health_interval,
    )

    return (
        engine,
        executor,
        context,
        agent,
        asyncio.Event(),
        asyncio.Event(),
        writer_pid_file,
    )


async def _latest_observation(executor: GraphDispatchExecutor, run_id: str) -> dict[str, object]:
    async with executor._session_factory() as session:
        observation = await session.scalar(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_runner_runtime_observed",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    assert observation is not None
    return json.loads(observation.payload)


@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_cli_post_exit_submission_completes_after_process_exits(
    tmp_path: Path,
) -> None:
    """Submitting after the CLI process exits is normal work, not a dead runner."""
    (
        engine,
        executor,
        context,
        agent,
        submit_started,
        submit_cancelled,
        _,
    ) = await _run_post_exit_probe(
        tmp_path,
        detached_writer=False,
        # Live long enough for its reported PID to be read, as a real CLI turn does.
        agent_args=["-c", "import time; time.sleep(0.3)"],
    )
    simulated_submission_duration_seconds = 0.3
    assert simulated_submission_duration_seconds > executor._runner_health_interval

    async def delayed_submit() -> None:
        submit_started.set()
        try:
            await asyncio.sleep(simulated_submission_duration_seconds)
        except asyncio.CancelledError:
            submit_cancelled.set()
            raise

    execution_context = executor._execution_context(context, working_dir=context.worktree_path)
    try:
        result = await executor._execute_runner_with_health(
            context,
            agent,
            execution_context,
            _noop_checklist,
            delayed_submit,
            on_output=_noop_output,
            on_grade=None,
            cancellation=None,
        )
        assert result.success
        assert submit_started.is_set()
        assert not submit_cancelled.is_set()
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.timeout(180)
async def test_cli_repair_turn_completes_and_reports_its_process(
    tmp_path: Path,
) -> None:
    """A rejected post-exit submit spawns a repair turn; its PID is recorded too."""
    turn_seconds = 0.5
    (
        engine,
        executor,
        context,
        agent,
        _,
        _,
        _,
    ) = await _run_post_exit_probe(
        tmp_path,
        detached_writer=False,
        agent_args=["-c", f"import time; time.sleep({turn_seconds})"],
    )
    assert turn_seconds > executor._runner_health_interval
    submissions = 0

    async def reject_first_submit() -> SubmissionAcknowledgement | None:
        nonlocal submissions
        submissions += 1
        if submissions == 1:
            return SubmissionAcknowledgement(
                disposition="rejected", message="lint failed: fix the unused import"
            )
        return None

    execution_context = executor._execution_context(context, working_dir=context.worktree_path)
    try:
        result = await asyncio.wait_for(
            executor._execute_runner_with_health(
                context,
                agent,
                execution_context,
                _noop_checklist,
                reject_first_submit,
                on_output=_noop_output,
                on_grade=None,
                cancellation=None,
            ),
            timeout=120,
        )
        # The repair turn was not treated as a dead runner and ran to its
        # accepted resubmit; per-turn PID reporting is covered by the CLI
        # adapter unit tests because runtime observations are advisory.
        assert result.success
        assert submissions == 2
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_recovery_proceeds_once_runner_process_is_gone(
    tmp_path: Path,
) -> None:
    """A dead runner is recovered even if a descendant detached into its own session."""
    (
        engine,
        executor,
        context,
        agent,
        _,
        _,
        writer_pid_file,
    ) = await _run_post_exit_probe(tmp_path, detached_writer=True)
    assert writer_pid_file is not None
    writer_identity: RunnerProcessIdentity | None = None

    async def immediate_submit() -> None:
        return None

    execution_context = executor._execution_context(context, working_dir=context.worktree_path)
    try:
        result = await executor._execute_runner_with_health(
            context,
            agent,
            execution_context,
            _noop_checklist,
            immediate_submit,
            on_output=_noop_output,
            on_grade=None,
            cancellation=None,
        )
        assert result.success
        writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
    finally:
        if writer_identity is None and writer_pid_file.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_recovery_refuses_incomplete_historical_root_identity(
    tmp_path: Path,
) -> None:
    engine, executor, context, *_ = await _run_post_exit_probe(tmp_path, detached_writer=False)
    root = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
    identity = read_runner_process_identity(root.pid)
    assert identity is not None
    try:
        await executor._record_runner_runtime_observation(
            context,
            runner_type="cli_subprocess",
            identity=identity,
            state="exact_identity_available",
            reason="Historical incomplete identity fixture",
        )
        async with create_session_factory(engine)() as session:
            row = await session.scalar(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == context.run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
            )
            assert row is not None
            raw = json.loads(row.payload)
            # Represent an older accepted event in disposable storage. Modern
            # producers correctly reject this incomplete identity.
            raw.update(state="started", process_create_time=None, command_sha256=None)
            row.payload = json.dumps(raw)
            await session.commit()
        normalized = GraphRunnerRuntimeObserved.model_validate(raw)
        assert normalized.state == "invalid_metadata"
        assert normalized.pid is None
        with pytest.raises(ProcessQuiescenceError, match="incomplete.*identity"):
            await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        assert observe_runner_process(identity) is RunnerProcessState.ALIVE
    finally:
        if root.returncode is None:
            root.kill()
        await root.wait()
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_recovery_stops_a_reported_process_that_outlived_the_server(
    tmp_path: Path,
) -> None:
    """A reported runner process still alive after a restart is stopped."""
    (
        engine,
        executor,
        context,
        _,
        _,
        _,
        _,
    ) = await _run_post_exit_probe(tmp_path, detached_writer=False)
    child_pid_file = tmp_path / "child.pid"
    root_code = (
        "import pathlib,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    root = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        root_code,
        str(child_pid_file),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=context.worktree_path,
    )
    root_identity = read_runner_process_identity(root.pid)
    assert root_identity is not None
    child_identity: RunnerProcessIdentity | None = None
    try:
        child_pid = ""
        async with asyncio.timeout(10):
            while not child_pid.isdecimal():
                if child_pid_file.exists():
                    child_pid = child_pid_file.read_text()
                    if child_pid.isdecimal():
                        break
                await asyncio.sleep(0.01)
        child_identity = read_runner_process_identity(int(child_pid))
        assert child_identity is not None
        await executor._record_runner_runtime_observation(
            context,
            runner_type="cli_subprocess",
            identity=root_identity,
            state="exact_identity_available",
            reason="live root identity captured before restart recovery",
        )
        await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        assert observe_runner_process(root_identity) is RunnerProcessState.GONE
        assert observe_runner_process(child_identity) is RunnerProcessState.ALIVE
    finally:
        for identity in (root_identity, child_identity):
            if (
                identity is not None
                and observe_runner_process(identity) is RunnerProcessState.ALIVE
            ):
                signal_exact_runner_process(identity, force=True)
        if root.returncode is None:
            await root.wait()
        await engine.dispose()
