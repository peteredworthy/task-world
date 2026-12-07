"""Managed recovery must keep owning a worktree across SQLite contention."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import event, text

from orchestrator.artifacts import ArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph import MAX_CALLBACK_BYTES, project_graph_projection_snapshot
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
    read_graph_lifecycle_view,
)
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionRejectedError,
    SubmissionRepairExhaustedError,
)
from orchestrator.runners.types import ExecutionContext, ExecutionResult, SubmitCallback
from orchestrator.workflow.graph_driver import GraphRunDriver
from orchestrator.workflow import EventSignalTransport, SignalConsumer, WorkflowSignal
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
    _routine_with_retry_budget,
    _shared_driver,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def test_expired_staged_worker_recovers_after_sqlite_writer_releases(tmp_path: Path) -> None:
    """An exhausted persistence retry cannot strand unaccepted worktree edits."""
    main_repo = tmp_path / "main"
    _init_repo(main_repo)
    worktree = tmp_path / "run-worktree"
    subprocess.run(
        ["git", "-C", str(main_repo), "worktree", "add", "-b", "run", str(worktree)],
        check=True,
        capture_output=True,
    )
    engine = create_engine(tmp_path / "graph.db")

    def short_busy_timeout(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", short_busy_timeout)
    await init_db(engine)
    sessions = create_session_factory(engine)
    clock = FixedClock()
    writer = sessions()
    lock_held = asyncio.Event()
    retries_exhausted = asyncio.Event()
    error_attempts = 0

    def count_error_writes(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        execution_context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal error_attempts
        if statement.lstrip().upper().startswith("INSERT INTO EVENTS_V2") and any(
            row.get("event_type") == "agent_error" for row in execution_context.compiled_parameters
        ):
            error_attempts += 1
            if error_attempts >= 10:
                retries_exhausted.set()

    event.listen(engine.sync_engine, "before_cursor_execute", count_error_writes)

    class StagedExpiringWorker(SubmitAgent):
        async def execute(
            self,
            context: ExecutionContext,
            _on_checklist_update: Any,
            on_submit: SubmitCallback,
            **_kwargs: Any,
        ) -> ExecutionResult:
            (Path(context.working_dir) / "unaccepted.txt").write_text("unaccepted change")
            result = await self._submit_and_result(on_submit)
            await writer.execute(text("BEGIN IMMEDIATE"))
            clock.advance(181)
            lock_held.set()
            return result

    run_id = "contention-after-staged-submission"
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=worktree,
        config={
            "graph_execution_budget": {
                "max_runner_starts": 16,
                "max_rejected_answers": 32,
                "max_execution_rejected_answers": 2,
                "max_execution_wall_seconds": 180,
                "max_run_wall_seconds": 2880,
                "max_executions_per_node": 1,
            }
        },
    )
    dispatched: list[str] = []
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.1)
    driver = _shared_driver(
        sessions,
        repo=worktree,
        agents={"worker": StagedExpiringWorker(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=clock,
        ids=SequentialIds(),
        process_registry=registry,
    )
    task = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(lock_held.wait(), 15)
        await asyncio.wait_for(retries_exhausted.wait(), 20)
        # Keep the writer long enough for both the error event and managed
        # recovery to exhaust their ordinary bounded SQLite retries.
        await asyncio.sleep(0.4)
        assert not task.done(), "a locked database cannot establish recovery or quiescence"
        assert registry.has_run_owners(run_id)
        locked_events = await _events(sessions, run_id)
        assert project_graph_projection_snapshot(locked_events).active_leases
        assert not any(item.event_type == "agent_died" for item in locked_events)
        assert not any(item.event_type == "runner_recovery_completed" for item in locked_events)
        assert (worktree / "unaccepted.txt").exists()
        with pytest.raises(ProcessQuiescenceError, match="did not quiesce"):
            await registry.quiesce_run(run_id)
        assert registry.has_run_owners(run_id)
    finally:
        await writer.rollback()
        await writer.close()

    try:
        outcome = await asyncio.wait_for(asyncio.shield(task), 20)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        event.remove(engine.sync_engine, "before_cursor_execute", count_error_writes)

    events = await _events(sessions, run_id)
    assert not outcome.completed
    assert dispatched == ["worker"]
    assert any(item.event_type == "runner_recovery_requested" for item in events)
    assert any(item.event_type == "runner_recovery_completed" for item in events)
    assert not any(item.event_type == "runner_execution_finalized" for item in events)
    assert project_graph_projection_snapshot(events).active_leases == {}
    assert not (worktree / "unaccepted.txt").exists()
    async with sessions() as session:
        stored = await create_wired_event_store_v2(session).get_stream(run_id)
    assert any(
        item.event_type == "agent_error" and "graph_execution_budget_exhausted" in item.payload
        for item in stored
    )
    await registry.quiesce_run(run_id)
    assert not registry.has_run_owners(run_id)
    await engine.dispose()


async def test_pre_agent_failure_is_reported_instead_of_misclassified_as_missing(
    tmp_path: Path,
) -> None:
    """A failed owned preparation task must reach the driver and operator."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "failed-before-runner-start"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    dispatched: list[str] = []
    registry = RunnerOwnedProcessRegistry()

    class FailingPreparationBarrier:
        async def wait_if_armed(self, **_kwargs: Any) -> None:
            raise PermissionError("pre-agent cleanup did not establish quiescence")

    def runtime_builder(
        session_factory: Any,
        runtime_clock: Any,
        id_gen: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        controller = GraphController(session_factory, runtime_clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, dispatched),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
            crash_barrier=FailingPreparationBarrier(),
            process_registry=registry,
        )
        return controller, executor

    driver = GraphRunDriver(
        sessions,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
    )
    try:
        with pytest.raises(PermissionError, match="pre-agent cleanup did not establish quiescence"):
            await driver.run(run_id)
        events = await _events(sessions, run_id)
        assert any(item.event_type == "runner_baseline_recorded" for item in events)
        assert not any(item.event_type == "agent_died" for item in events)
        assert not any(item.event_type == "runner_recovery_completed" for item in events)
        assert registry.has_run_owners(run_id)
        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        assert any(
            item.event_type == "agent_error"
            and "PermissionError" in item.payload
            and "pre-agent cleanup did not establish quiescence" in item.payload
            for item in stored
        )
        # A fallback command cannot sidestep unresolved managed recovery, even
        # if a replacement driver no longer has this process-local registry.
        projection = project_graph_projection_snapshot(events)
        (lease,) = projection.active_leases.values()
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        result = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "agent_died",
            {
                "lease_id": lease["lease_id"],
                "execution_id": lease["execution_id"],
                "reason": "runtime_execution_missing_no_callback",
            },
        )
        assert [item.event_type for item in result.events] == ["command_rejected"]
        assert "managed" in result.events[0].payload["reason"]
        with pytest.raises(ProcessQuiescenceError, match="pre-agent cleanup"):
            await registry.quiesce_run(run_id)
        async with sessions() as session:
            pending = await EventSignalTransport(create_wired_event_store_v2(session)).pending(
                run_id
            )
        pause = next(item for item in pending if item.signal_type == WorkflowSignal.PAUSE)
        assert pause.payload["reason"] == "graph_driver_crashed"
        assert pause.payload["error_detail"] == "pre-agent cleanup did not establish quiescence"
        consumer = SignalConsumer(
            sessions,
            _create_service,
            graph_execution_quiescer=registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=registry.has_run_owners,
        )
        await consumer._process_run(run_id)
        async with sessions() as session:
            readback = await read_graph_lifecycle_view(session, run_id)
        assert readback.status == "stopping"
        assert "pre-agent cleanup" in (readback.last_error or "")
        assert not any(item.event_type == "agent_died" for item in await _events(sessions, run_id))
    finally:
        await engine.dispose()


async def test_worktree_lock_cancellation_keeps_ownership_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_pre_agent_cancellation_keeps_recovery_owned(tmp_path, "lock")


async def test_baseline_capture_cancellation_keeps_ownership_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_pre_agent_cancellation_keeps_recovery_owned(tmp_path, "capture")


async def test_baseline_cancellation_keeps_recovery_owned_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_pre_agent_cancellation_keeps_recovery_owned(tmp_path, "baseline")


async def test_pre_agent_cancellation_keeps_recovery_owned_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_pre_agent_cancellation_keeps_recovery_owned(tmp_path, "pre_start")


async def _assert_pre_agent_cancellation_keeps_recovery_owned(
    tmp_path: Path, phase: Literal["lock", "capture", "baseline", "pre_start"]
) -> None:
    """A cancelled preparation cannot release its lease before recovery is durable."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")

    def short_busy_timeout(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", short_busy_timeout)
    await init_db(engine)
    sessions = create_session_factory(engine)
    writer = sessions()
    writer_held = asyncio.Event()
    capture_started = asyncio.Event()
    release_capture = threading.Event()
    loop = asyncio.get_running_loop()
    worktree_lock = asyncio.Lock()
    if phase == "lock":
        await worktree_lock.acquire()

    class LockAndWaitBeforeGate:
        async def wait_if_armed(self, **_kwargs: Any) -> None:
            if phase == "pre_start":
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_held.set()
                await asyncio.Event().wait()

    class LockWhileRecordingBaseline(GraphDispatchExecutor):
        @asynccontextmanager
        async def _owned_worktree_execution(
            self, context: Any, cancellation: Any
        ) -> AsyncIterator[None]:
            if phase == "lock":
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_held.set()
            async with super()._owned_worktree_execution(context, cancellation):
                yield

        async def _run_worktree_boundary(
            self, operation: Any, /, *args: object, **kwargs: object
        ) -> Any:
            if phase == "capture" and operation.__name__ == "capture_worktree_file_state_baseline":
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_held.set()

                def capture_and_wait(*inner_args: Any, **inner_kwargs: Any) -> Any:
                    result = operation(*inner_args, **inner_kwargs)
                    loop.call_soon_threadsafe(capture_started.set)
                    release_capture.wait()
                    return result

                return await super()._run_worktree_boundary(capture_and_wait, *args, **kwargs)
            return await super()._run_worktree_boundary(operation, *args, **kwargs)

        async def _record_runner_baseline(self, context: Any, baseline: Any) -> None:
            if phase == "baseline":
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_held.set()
            await super()._record_runner_baseline(context, baseline)

    clock = FixedClock()
    ids = SequentialIds()
    run_id = "cancelled-pre-agent-under-sqlite-contention"
    await _create_graph_run(sessions, _routine_with_retry_budget(1), run_id=run_id, repo=repo)
    dispatched: list[str] = []
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.15)

    def runtime_builder(
        session_factory: Any,
        runtime_clock: Any,
        id_gen: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        controller = GraphController(session_factory, runtime_clock, id_gen, auto_dispatch=False)
        executor = LockWhileRecordingBaseline(
            session_factory,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, dispatched),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
            crash_barrier=LockAndWaitBeforeGate(),
            process_registry=registry,
            worktree_execution_lock=worktree_lock,
        )
        return controller, executor

    driver = GraphRunDriver(
        sessions, _create_service, clock=clock, id_gen=ids, runtime_builder=runtime_builder
    )
    task = asyncio.create_task(driver.run(run_id))
    released = False
    try:
        try:
            await asyncio.wait_for(writer_held.wait(), 15)
            if phase == "capture":
                await asyncio.wait_for(capture_started.wait(), 15)
            for _ in range(2):
                with pytest.raises(ProcessQuiescenceError, match="did not quiesce"):
                    await registry.quiesce_run(run_id)
                assert registry.has_run_owners(run_id)
            assert project_graph_projection_snapshot(await _events(sessions, run_id)).active_leases
            if phase == "capture":
                release_capture.set()
                with pytest.raises(ProcessQuiescenceError, match="did not quiesce"):
                    await registry.quiesce_run(run_id)
                assert registry.has_run_owners(run_id)
        finally:
            release_capture.set()
            await writer.rollback()
            await writer.close()
            released = True
        outcome = await asyncio.wait_for(asyncio.shield(task), 20)
        assert not outcome.completed
        events = await _events(sessions, run_id)
        if phase in {"lock", "capture"}:
            assert any(item.event_type == "agent_died" for item in events)
            assert not any(item.event_type == "runner_baseline_recorded" for item in events)
        else:
            assert any(item.event_type == "runner_recovery_requested" for item in events)
            assert any(item.event_type == "runner_recovery_completed" for item in events)
        assert not project_graph_projection_snapshot(events).active_leases
        await registry.quiesce_run(run_id)
        assert not registry.has_run_owners(run_id)
    finally:
        release_capture.set()
        if phase == "lock" and worktree_lock.locked():
            worktree_lock.release()
        if not released:
            await writer.rollback()
            await writer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_invalid_baseline_gate_recovers_managed_attempt_with_diagnostic(
    tmp_path: Path,
) -> None:
    """A real gate error settles its baseline before releasing the lease."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    config = repo / ".task-world" / "config.yaml"
    config.parent.mkdir()
    config.write_text("[]\n")
    subprocess.run(["git", "add", str(config.relative_to(repo))], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "add invalid gate config",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "invalid-baseline-gate"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    dispatched: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=FixedClock(),
        ids=SequentialIds(),
    )
    try:
        outcome = await driver.run(run_id)
        events = await _events(sessions, run_id)
        assert not outcome.completed
        assert dispatched == ["worker"]
        assert any(item.event_type == "runner_recovery_requested" for item in events)
        assert any(item.event_type == "runner_recovery_completed" for item in events)
        assert not any(item.event_type == "agent_died" for item in events)
        assert project_graph_projection_snapshot(events).active_leases == {}
        assert any(
            item.event_type == "runner_recovery_requested"
            and "must contain a YAML object" in (item.payload.get("error_detail") or "")
            for item in events
        )
        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        assert any(
            item.event_type == "agent_error" and "must contain a YAML object" in item.payload
            for item in stored
        )
    finally:
        await engine.dispose()


async def test_repeated_quiescence_keeps_baseline_recovery_owned_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "baseline")


async def test_repeated_quiescence_keeps_runner_recovery_owned_during_sqlite_contention(
    tmp_path: Path,
) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "runner")


async def test_repeated_quiescence_keeps_rejected_submission_recovery_owned(tmp_path: Path) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "rejected")


async def test_repeated_quiescence_keeps_exhausted_repair_recovery_owned(tmp_path: Path) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "exhausted")


async def test_repeated_quiescence_keeps_invalid_contract_recovery_owned(tmp_path: Path) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "invalid")


async def test_repeated_quiescence_preserves_clean_return_submission_rejection(
    tmp_path: Path,
) -> None:
    await _assert_repeated_quiescence_keeps_error_recovery_owned(tmp_path, "clean_rejected")


async def _assert_repeated_quiescence_keeps_error_recovery_owned(
    tmp_path: Path,
    failure_phase: Literal[
        "baseline", "runner", "rejected", "exhausted", "invalid", "clean_rejected"
    ],
) -> None:
    """Cancellation cannot discard a pending diagnostic and managed recovery."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    if failure_phase == "baseline":
        config = repo / ".task-world" / "config.yaml"
        config.parent.mkdir()
        config.write_text("[]\n")
        subprocess.run(["git", "add", str(config.relative_to(repo))], cwd=repo, check=True)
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
    engine = create_engine(tmp_path / "graph.db")

    def short_busy_timeout(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", short_busy_timeout)
    await init_db(engine)
    sessions = create_session_factory(engine)
    writer = sessions()
    writer_held = asyncio.Event()
    retries_exhausted = asyncio.Event()
    error_attempts = 0

    def count_error_writes(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        execution_context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal error_attempts
        if statement.lstrip().upper().startswith("INSERT INTO EVENTS_V2") and any(
            row.get("event_type") == "agent_error" for row in execution_context.compiled_parameters
        ):
            error_attempts += 1
            if error_attempts >= 10:
                retries_exhausted.set()

    event.listen(engine.sync_engine, "before_cursor_execute", count_error_writes)

    class LockAfterBaseline:
        async def wait_if_armed(self, **_kwargs: Any) -> None:
            if failure_phase == "baseline":
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_held.set()

    class FailingWorker(SubmitAgent):
        async def execute(
            self, _context: ExecutionContext, _on_update: Any, on_submit: Any, **_kwargs: Any
        ) -> ExecutionResult:
            if failure_phase == "clean_rejected":
                try:
                    await on_submit({"oversized": "x" * (MAX_CALLBACK_BYTES + 1)})
                except SubmissionRejectedError:
                    pass
                else:
                    raise AssertionError("oversized callback must be rejected")
            await writer.execute(text("BEGIN IMMEDIATE"))
            writer_held.set()
            if failure_phase == "clean_rejected":
                return ExecutionResult(success=True)
            if failure_phase == "rejected":
                raise SubmissionRejectedError(
                    SubmissionAcknowledgement(disposition="rejected", message="sibling rejection")
                )
            if failure_phase == "exhausted":
                raise SubmissionRepairExhaustedError("codex_server", "first", "last")
            if failure_phase == "invalid":
                raise InvalidExecutionContractError("late invalid execution contract")
            raise RuntimeError("runner failed while SQLite was busy")

    clock = FixedClock()
    ids = SequentialIds()
    run_id = "cancelled-baseline-recovery-under-sqlite-contention"
    await _create_graph_run(sessions, _routine_with_retry_budget(1), run_id=run_id, repo=repo)
    dispatched: list[str] = []
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.15)

    def runtime_builder(
        session_factory: Any,
        runtime_clock: Any,
        id_gen: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        controller = GraphController(session_factory, runtime_clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            AgentFactory(
                {
                    "worker": SubmitAgent() if failure_phase == "baseline" else FailingWorker(),
                    "verifier": GradingAgent("pass"),
                },
                dispatched,
            ),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
            crash_barrier=LockAfterBaseline(),
            process_registry=registry,
        )
        return controller, executor

    driver = GraphRunDriver(
        sessions, _create_service, clock=clock, id_gen=ids, runtime_builder=runtime_builder
    )
    task = asyncio.create_task(driver.run(run_id))
    released = False
    try:
        try:
            await asyncio.wait_for(writer_held.wait(), 15)
            if failure_phase != "clean_rejected":
                await asyncio.wait_for(retries_exhausted.wait(), 20)
            # Include cancellation after the telemetry writer exhausts its
            # bounded retry, while the SQLite writer is still held.
            await asyncio.sleep(0.8)
            for _ in range(2):
                with pytest.raises(ProcessQuiescenceError, match="did not quiesce"):
                    await registry.quiesce_run(run_id)
                assert registry.has_run_owners(run_id)
            locked_events = await _events(sessions, run_id)
            assert project_graph_projection_snapshot(locked_events).active_leases
            assert not any(item.event_type == "agent_died" for item in locked_events)
            assert not any(item.event_type == "runner_recovery_completed" for item in locked_events)
        finally:
            await writer.rollback()
            await writer.close()
            released = True

        outcome = await asyncio.wait_for(asyncio.shield(task), 20)
        assert not outcome.completed
        events = await _events(sessions, run_id)
        assert any(item.event_type == "runner_recovery_requested" for item in events)
        assert any(item.event_type == "runner_recovery_completed" for item in events)
        assert not any(item.event_type == "agent_died" for item in events)
        assert not project_graph_projection_snapshot(events).active_leases
        async with sessions() as session:
            stored = await create_wired_event_store_v2(session).get_stream(run_id)
        expected_error = {
            "baseline": "must contain a YAML object",
            "runner": "runner failed while SQLite was busy",
            "rejected": "sibling rejection",
            "exhausted": "submission repair exhausted",
            "invalid": "late invalid execution contract",
            "clean_rejected": "submit envelope exceeds",
        }[failure_phase]
        if failure_phase != "clean_rejected":
            assert any(
                item.event_type == "agent_error" and expected_error in item.payload
                for item in stored
            )
        if failure_phase in {"rejected", "exhausted", "invalid", "clean_rejected"}:
            expected_reason = {
                "rejected": "submission_format_rejected",
                "exhausted": "submission_repair_exhausted",
                "invalid": "invalid_planner_proposal",
                "clean_rejected": "submission_format_rejected",
            }[failure_phase]
            requests = [
                item.payload for item in events if item.event_type == "runner_recovery_requested"
            ]
            assert any(
                payload.get("reason") == expected_reason
                and expected_error in (payload.get("error_detail") or "")
                for payload in requests
            ), [(payload.get("reason"), payload.get("error_detail")) for payload in requests]
        await registry.quiesce_run(run_id)
        assert not registry.has_run_owners(run_id)
    finally:
        if not released:
            await writer.rollback()
            await writer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        event.remove(engine.sync_engine, "before_cursor_execute", count_error_writes)
        await engine.dispose()
