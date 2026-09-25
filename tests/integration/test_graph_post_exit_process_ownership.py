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
    RunnerOwnedProcessRegistry,
    StaticGraphAgentFactory,
    assemble_graph_dispatch_context,
    seed_run,
)
from orchestrator.graph_runtime.errors import ProcessQuiescenceError, RunnerProcessMissingError
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessIdentity,
    RunnerProcessState,
    observe_runner_process,
    read_runner_process_identity,
    signal_exact_runner_process,
)
from orchestrator.runners import CLIAgent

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
                            "requirements": [{"id": "req-1", "desc": "Stay fenced."}],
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


async def _run_post_exit_probe(
    tmp_path: Path,
    *,
    detached_writer: bool,
    health_interval: float = 0.03,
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
    else:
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
        runner_metadata_start_deadline=2.0,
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


async def test_unsupported_cli_post_exit_submission_is_cancelled_on_root_exit(
    tmp_path: Path,
) -> None:
    """Characterize the unsupported adapter path; this is not liveness acceptance."""
    (
        engine,
        executor,
        context,
        agent,
        submit_started,
        submit_cancelled,
        _,
    ) = await _run_post_exit_probe(tmp_path, detached_writer=False)
    simulated_submission_duration_seconds = 0.2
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
        with pytest.raises(RunnerProcessMissingError, match="identity disappeared"):
            await executor._execute_runner_with_health(
                context,
                agent,
                execution_context,
                _noop_checklist,
                delayed_submit,
                on_output=_noop_output,
                on_grade=None,
                cancellation=None,
            )
        assert submit_started.is_set()
        assert submit_cancelled.is_set()
        async with executor._session_factory() as session:
            observation = await session.scalar(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == context.run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        assert observation is not None
        payload = json.loads(observation.payload)
        assert payload["state"] == "missing"
        identity = RunnerProcessIdentity(
            pid=payload["pid"],
            create_time=payload["process_create_time"],
            command_sha256=payload["command_sha256"],
        )
        assert observe_runner_process(identity) is RunnerProcessState.GONE
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_detached_descendant_keeps_recovery_fenced_after_cli_root_exit(
    tmp_path: Path,
) -> None:
    (
        engine,
        executor,
        context,
        agent,
        submit_started,
        submit_cancelled,
        writer_pid_file,
    ) = await _run_post_exit_probe(tmp_path, detached_writer=True)
    simulated_submission_duration_seconds = 0.2
    assert simulated_submission_duration_seconds > executor._runner_health_interval

    async def delayed_submit() -> None:
        submit_started.set()
        try:
            await asyncio.sleep(simulated_submission_duration_seconds)
        except asyncio.CancelledError:
            submit_cancelled.set()
            raise

    execution_context = executor._execution_context(context, working_dir=context.worktree_path)
    assert writer_pid_file is not None
    marker = tmp_path / "detached-writer.txt"
    writer_identity = None
    try:
        with pytest.raises(RunnerProcessMissingError, match="identity disappeared"):
            await executor._execute_runner_with_health(
                context,
                agent,
                execution_context,
                _noop_checklist,
                delayed_submit,
                on_output=_noop_output,
                on_grade=None,
                cancellation=None,
            )
        assert submit_started.is_set()
        assert submit_cancelled.is_set()
        assert writer_pid_file.exists()
        writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        assert writer_identity is not None
        assert observe_runner_process(writer_identity) is RunnerProcessState.ALIVE
        with pytest.raises(ProcessQuiescenceError, match="descendant ownership cannot be proven"):
            await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        size_before = marker.stat().st_size
        await asyncio.sleep(0.05)
        assert marker.stat().st_size > size_before
    finally:
        if writer_identity is None and writer_pid_file.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_fast_cli_submit_cannot_prove_detached_writer_is_gone(
    tmp_path: Path,
) -> None:
    (
        engine,
        executor,
        context,
        agent,
        _,
        _,
        writer_pid_file,
    ) = await _run_post_exit_probe(
        tmp_path,
        detached_writer=True,
        health_interval=0.5,
    )
    assert writer_pid_file is not None
    marker = tmp_path / "detached-writer.txt"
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
        assert writer_identity is not None
        assert observe_runner_process(writer_identity) is RunnerProcessState.ALIVE
        with pytest.raises(ProcessQuiescenceError, match="descendant ownership cannot be proven"):
            await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        size_before = marker.stat().st_size
        await asyncio.sleep(0.05)
        assert marker.stat().st_size > size_before
    finally:
        if writer_identity is None and writer_pid_file.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        await engine.dispose()


@pytest.mark.graph_qualification
async def test_observed_tree_drain_cannot_prove_reparented_writer_is_gone(
    tmp_path: Path,
) -> None:
    (
        engine,
        executor,
        context,
        _,
        _,
        _,
        _,
    ) = await _run_post_exit_probe(tmp_path, detached_writer=False)
    writer_pid_file = tmp_path / "reparented-writer.pid"
    marker = tmp_path / "reparented-writer.txt"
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
        "while True: time.sleep(1)\n"
    )
    root = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        root_code,
        writer_code,
        str(writer_pid_file),
        str(marker),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=context.worktree_path,
    )
    root_identity = read_runner_process_identity(root.pid)
    assert root_identity is not None
    writer_identity: RunnerProcessIdentity | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 3.0
        while not writer_pid_file.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert writer_pid_file.exists()
        writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        assert writer_identity is not None
        await executor._record_runner_runtime_observation(
            context,
            runner_type="cli_subprocess",
            identity=root_identity,
            state="exact_identity_available",
            reason="real root identity captured before observed tree drain",
        )
        with pytest.raises(ProcessQuiescenceError, match="descendant ownership cannot be proven"):
            await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        await root.wait()
        assert observe_runner_process(writer_identity) is RunnerProcessState.ALIVE
        async with executor._session_factory() as session:
            observation = await session.scalar(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == context.run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        assert observation is not None
        assert json.loads(observation.payload)["state"] == "process_tree_quiesced"
        with pytest.raises(ProcessQuiescenceError, match="descendant ownership cannot be proven"):
            await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
        size_before = marker.stat().st_size
        await asyncio.sleep(0.05)
        assert marker.stat().st_size > size_before
    finally:
        if observe_runner_process(root_identity) is RunnerProcessState.ALIVE:
            signal_exact_runner_process(root_identity, force=True)
        await root.wait()
        if writer_identity is None and writer_pid_file.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_file.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        await engine.dispose()
