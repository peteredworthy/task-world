"""Integration tests: executor loop never leaves a run ACTIVE after exit.

These tests run the real ``_run_agent_loop`` against a real in-memory DB.
For every ``NoTaskReason`` path, the loop hits ``_find_next_task`` **before**
``_execute_task``, so if the DB state triggers a NoTaskReason the agent is
never instantiated — no mocks needed.

The pure unit tests in ``test_executor_state_machine.py`` verify the decision
logic (``resolve_no_task_action``).  These tests verify the loop actually
uses it and acts on the result.  If someone adds a new ``break`` that
bypasses ``resolve_no_task_action``, or ignores the returned action, these
tests catch it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api.app import create_app
from orchestrator.config import AgentRunnerType, GateType, RoutineSource, RunStatus, TaskStatus
from orchestrator.config.models import GateConfig, RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.db import RunRepository
from orchestrator.db.access.mutations import save_run
from orchestrator.runners.executor import AgentRunnerExecutor, NoTaskReason
from orchestrator.state.factory import create_run_from_routine
from orchestrator.workflow.service import WorkflowService
from orchestrator.workflow import ExecutorCallbacks, RunWorkflow
from orchestrator.workflow.legacy_policy import (
    LegacyRuntimeObservation,
    decide_legacy_runtime_observation,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _await_agent_loop(executor: AgentRunnerExecutor, run_id: str) -> None:
    """Wait for the executor's background agent-loop task to finish."""
    task = executor._running_tasks.get(run_id)
    if task is not None:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    for _tid, t in list(executor._running_tasks.items()):
        if not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


def _make_service_args(session: AsyncSession) -> dict:
    from orchestrator.db import create_wired_event_store_v2
    from orchestrator.workflow import LocalAutoVerifyRunner
    from orchestrator.workflow import PersistentEventEmitter

    repo = RunRepository(session)
    event_store = create_wired_event_store_v2(session)
    emitter = PersistentEventEmitter(event_store)
    return dict(
        session=session,
        repo=repo,
        event_store_v2=event_store,
        event_emitter=emitter,
        auto_verify_runner=LocalAutoVerifyRunner(),
    )


def _minimal_routine(**step_kwargs: object) -> RoutineConfig:
    """Build a RoutineConfig with one step and one task."""
    return RoutineConfig(
        id="test-routine",
        name="Test Routine",
        steps=[
            StepConfig(
                id="S-01",
                title="Step 1",
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Task 1",
                        task_context="do something",
                    )
                ],
                **step_kwargs,  # type: ignore[arg-type]
            )
        ],
    )


async def _create_active_run(
    session_factory: async_sessionmaker[AsyncSession],
    routine: RoutineConfig,
) -> str:
    """Create a run in the DB as ACTIVE with routine_embedded set.

    Returns the run_id.
    """
    async with session_factory() as session:
        service = WorkflowService(**_make_service_args(session))
        run = create_run_from_routine(
            routine=routine,
            repo_name="test-project",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
        ).model_copy(update={"execution_mode": "legacy"})
        run.routine_embedded = routine.model_dump(mode="json")
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {}
        run = await service.create_run(run)
        run_id = run.id

        # Start the run to make it ACTIVE
        await service.apply_start_run(run_id)
        await session.commit()
        return run_id


async def _mutate_run_for_reason(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    reason: NoTaskReason,
) -> None:
    """Mutate the run's task/step state in DB to trigger the given reason."""
    async with session_factory() as session:
        repo = RunRepository(session)
        run = await repo.get(run_id)

        if reason == NoTaskReason.ALL_COMPLETE:
            for step in run.steps:
                step.completed = True
                for task in step.tasks:
                    task.status = TaskStatus.COMPLETED
        elif reason == NoTaskReason.BLOCKED_BY_GATE:
            # Gate is set via routine_embedded — no mutation needed,
            # the factory already includes a gate. Task stays PENDING.
            pass
        elif reason == NoTaskReason.PENDING_USER_ACTION:
            run.steps[0].tasks[0].status = TaskStatus.PENDING_USER_ACTION
        elif reason == NoTaskReason.NO_ACTIONABLE_TASKS:
            for task in run.steps[0].tasks:
                task.status = TaskStatus.COMPLETED
            run.steps[0].completed = False

        await save_run(repo.session, run)
        await session.commit()


@pytest.mark.asyncio
async def test_stale_executor_crash_does_not_replace_operator_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "stale-crash-pause.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())

    async with factory() as stale_session:
        stale = WorkflowService(**_make_service_args(stale_session))
        assert (await stale.get_run(run_id)).status == RunStatus.ACTIVE
        async with factory() as operator_session:
            operator = WorkflowService(**_make_service_args(operator_session))
            await operator.apply_pause_run(
                run_id, reason="manual_pause", error_detail="operator intervened"
            )
        await stale.apply_pause_run(run_id, reason="executor_crash", refresh_existing=False)

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "manual_pause"
    assert persisted.last_error == "operator intervened"
    await engine.dispose()


async def test_emergency_crash_handler_preserves_newer_operator_diagnostics(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "emergency-crash-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())

    class PauseOperatorAfterCrashObservation(WorkflowService):
        async def get_run(self, observed_run_id: str):
            observed = await super().get_run(observed_run_id)
            async with factory() as operator_session:
                operator = WorkflowService(**_make_service_args(operator_session))
                await operator.apply_pause_run(
                    observed_run_id,
                    reason="manual_pause",
                    error_detail="operator intervened",
                )
            return observed

    async def create_stale_service(session: AsyncSession) -> WorkflowService:
        return PauseOperatorAfterCrashObservation(**_make_service_args(session))

    executor = AgentRunnerExecutor(session_factory=factory, service_factory=create_stale_service)
    await executor._emergency_pause(run_id, "executor died")

    async with factory() as session:
        persisted = await RunRepository(session).get(run_id)
        assert persisted.status == RunStatus.PAUSED
        assert persisted.pause_reason == "manual_pause"
        assert persisted.last_error == "operator intervened"
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def app() -> AsyncGenerator[FastAPI, None]:
    """Create test app with in-memory database."""
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    await init_db(app.state.engine)
    yield app
    await app.state.engine.dispose()


@pytest.fixture
async def session_factory(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    sf: async_sessionmaker[AsyncSession] = app.state.session_factory
    return sf


# ---------------------------------------------------------------------------
# Expected post-loop states
# ---------------------------------------------------------------------------

# FAN_OUT_IN_PROGRESS is no longer reachable from _find_next_task because
# FAN_OUT_RUNNING tasks are now returned as actionable tasks for re-execution.
_UNREACHABLE_REASONS = {NoTaskReason.FAN_OUT_IN_PROGRESS}

EXPECTED_POST_LOOP_STATE: dict[NoTaskReason, tuple[RunStatus, str | None]] = {
    NoTaskReason.ALL_COMPLETE: (RunStatus.COMPLETED, None),
    NoTaskReason.BLOCKED_BY_GATE: (RunStatus.PAUSED, "awaiting_approval"),
    NoTaskReason.PENDING_USER_ACTION: (RunStatus.PAUSED, "awaiting_user_input"),
    NoTaskReason.NO_ACTIONABLE_TASKS: (RunStatus.PAUSED, "no_actionable_tasks"),
}

# Map reason → routine factory (BLOCKED_BY_GATE needs a gate in the routine)
_ROUTINE_FOR_REASON: dict[NoTaskReason, RoutineConfig] = {
    NoTaskReason.BLOCKED_BY_GATE: _minimal_routine(gate=GateConfig(type=GateType.HUMAN_APPROVAL)),
}


def _routine_for_reason(reason: NoTaskReason) -> RoutineConfig:
    return _ROUTINE_FOR_REASON.get(reason, _minimal_routine())


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestExecutorLoopNeverLeavesActive:
    """Integration: real loop, real DB, no agents."""

    def test_all_reasons_covered(self) -> None:
        assert set(EXPECTED_POST_LOOP_STATE) | _UNREACHABLE_REASONS == set(NoTaskReason)

    async def test_run_not_active_after_loop(
        self,
        app: FastAPI,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        reason = next(r for r in NoTaskReason if r not in _UNREACHABLE_REASONS)
        routine = _routine_for_reason(reason)

        # 1. Create ACTIVE run
        run_id = await _create_active_run(session_factory, routine)

        # 2. Mutate DB state to trigger the desired reason
        await _mutate_run_for_reason(session_factory, run_id, reason)

        # 3. Spawn executor — it will read DB, hit _find_next_task, and exit
        executor = AgentRunnerExecutor(
            session_factory=session_factory,
            service_factory=app.state.service_factory,
            spawn_agents=True,
        )
        executor.spawn_for_run(run_id, AgentRunnerType.CLI_SUBPROCESS, {})

        # 4. Wait for loop to finish
        await _await_agent_loop(executor, run_id)

        # 5. Read final state from DB
        async with session_factory() as session:
            run = await RunRepository(session).get(run_id)

        # THE INVARIANT: run is never left ACTIVE
        assert run.status != RunStatus.ACTIVE, (
            f"Run left ACTIVE after loop exit for {reason.value}! This is the death-loop bug."
        )

        # Verify specific expected state
        expected_status, expected_pause_reason = EXPECTED_POST_LOOP_STATE[reason]
        assert run.status == expected_status, (
            f"For {reason.value}: expected status={expected_status.value}, got {run.status.value}"
        )
        if expected_pause_reason is not None:
            assert run.pause_reason == expected_pause_reason, (
                f"For {reason.value}: expected pause_reason={expected_pause_reason!r}, "
                f"got {run.pause_reason!r}"
            )

        # Executor cleaned up
        assert run_id not in executor._running_tasks
        assert run_id not in executor._heartbeats

    async def test_heartbeat_cleared_after_loop(
        self,
        app: FastAPI,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Heartbeat dict is cleaned up after loop exits."""
        routine = _minimal_routine()
        run_id = await _create_active_run(session_factory, routine)

        # Make all tasks complete so the loop exits quickly
        await _mutate_run_for_reason(session_factory, run_id, NoTaskReason.ALL_COMPLETE)

        executor = AgentRunnerExecutor(
            session_factory=session_factory,
            service_factory=app.state.service_factory,
            spawn_agents=True,
        )
        executor.spawn_for_run(run_id, AgentRunnerType.CLI_SUBPROCESS, {})
        await _await_agent_loop(executor, run_id)

        assert run_id not in executor._heartbeats
        assert not executor.is_running(run_id)

    async def test_executor_exit_preserves_gate_pause_from_runtime_owner(
        self,
        app: FastAPI,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        run_id = await _create_active_run(
            session_factory,
            _minimal_routine(gate=GateConfig(type=GateType.HUMAN_APPROVAL)),
        )
        executor = AgentRunnerExecutor(
            session_factory=session_factory,
            service_factory=app.state.service_factory,
            spawn_agents=True,
        )
        executor.spawn_for_run(run_id, AgentRunnerType.CLI_SUBPROCESS, {})
        await _await_agent_loop(executor, run_id)

        async with session_factory() as session:
            run = await RunRepository(session).get(run_id)
        owner = decide_legacy_runtime_observation(
            run.model_copy(update={"pause_reason": "awaiting_approval"}),
            LegacyRuntimeObservation.EXECUTOR_EXITED,
        )

        assert owner.no_op is True
        assert run.status == RunStatus.PAUSED
        assert run.pause_reason == owner.reason == "awaiting_approval"


async def test_stale_active_executor_exit_preserves_newer_gate_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "executor-exit-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())
    observed_active = asyncio.Event()
    allow_application = asyncio.Event()

    async def create_delayed_service(session: AsyncSession) -> WorkflowService:
        observed_active.set()
        await allow_application.wait()
        return WorkflowService(**_make_service_args(session))

    workflow = RunWorkflow(
        run_id,
        callbacks=ExecutorCallbacks(
            session_factory=factory,
            create_service=create_delayed_service,
        ),
    )
    applying = asyncio.create_task(workflow._apply_executor_exit())
    await asyncio.wait_for(observed_active.wait(), timeout=2)

    async with factory() as competitor_session:
        competitor = WorkflowService(**_make_service_args(competitor_session))
        await competitor.apply_pause_run(run_id, reason="awaiting_approval")
    allow_application.set()
    await asyncio.wait_for(applying, timeout=2)

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "awaiting_approval"
    await engine.dispose()


async def test_gate_broadcast_preserves_newer_manual_pause_diagnostics(tmp_path: Path) -> None:
    """A manual pause accepted during gate broadcast wins guarded application."""
    engine = create_engine(str(tmp_path / "manual-pause-gate-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(
        factory,
        _minimal_routine(gate=GateConfig(type=GateType.HUMAN_APPROVAL)),
    )

    class _PauseDuringApprovalBroadcast:
        async def broadcast_event(self, event: object) -> None:
            if getattr(event, "event_type", None) != "approval_requested":
                return
            async with factory() as competitor_session:
                competitor = WorkflowService(**_make_service_args(competitor_session))
                await competitor.apply_pause_run(
                    run_id,
                    reason="manual_pause",
                    error_detail="operator hold",
                )

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(**_make_service_args(session))

    executor = AgentRunnerExecutor(
        session_factory=factory,
        service_factory=create_service,
        connection_manager=_PauseDuringApprovalBroadcast(),
        spawn_agents=True,
    )
    executor.spawn_for_run(run_id, AgentRunnerType.CLI_SUBPROCESS, {})
    await _await_agent_loop(executor, run_id)

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "manual_pause"
    assert persisted.last_error == "operator hold"
    await engine.dispose()


async def test_approval_request_targets_gate_after_skipped_step(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "skipped-before-gate.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    routine = RoutineConfig(
        id="skipped-before-gate",
        name="Skipped before gate",
        steps=[
            StepConfig(
                id="S-01",
                title="Skipped",
                tasks=[TaskConfig(id="T-01", title="Skipped task", task_context="skip")],
            ),
            StepConfig(
                id="S-02",
                title="Approval",
                gate=GateConfig(type=GateType.HUMAN_APPROVAL),
                tasks=[TaskConfig(id="T-02", title="Approval task", task_context="approve")],
            ),
        ],
    )
    run_id = await _create_active_run(factory, routine)
    blocking_step_id = ""
    async with factory() as session:
        repo = RunRepository(session)
        run = await repo.get(run_id)
        blocking_step_id = run.steps[1].id
        run.steps[0].skipped = True
        run.current_step_index = 1
        await save_run(session, run)
        await session.commit()

    class CaptureApproval:
        step_ids: list[str] = []

        async def broadcast_event(self, event: object) -> None:
            if getattr(event, "event_type", None) == "approval_requested":
                self.step_ids.append(getattr(event, "step_id"))

    capture = CaptureApproval()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(**_make_service_args(session))

    executor = AgentRunnerExecutor(
        session_factory=factory,
        service_factory=create_service,
        connection_manager=capture,
        spawn_agents=True,
    )
    executor.spawn_for_run(run_id, AgentRunnerType.CLI_SUBPROCESS, {})
    await _await_agent_loop(executor, run_id)

    assert capture.step_ids == [blocking_step_id]
    async with factory() as session:
        persisted = await RunRepository(session).get(run_id)
        assert persisted.pause_reason == "awaiting_approval"
    await engine.dispose()


async def test_queued_executor_start_preserves_newer_manual_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "queued-executor-start.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())
    startup_waiting = asyncio.Event()
    release_startup = asyncio.Event()
    service_calls = 0

    async def create_service(session: AsyncSession) -> WorkflowService:
        nonlocal service_calls
        service_calls += 1
        if service_calls == 1:
            startup_waiting.set()
            await release_startup.wait()
        return WorkflowService(**_make_service_args(session))

    async def monitor(_run_id: str, _runner: object) -> None:
        await asyncio.Event().wait()

    executor = AgentRunnerExecutor(
        session_factory=factory,
        service_factory=create_service,
        spawn_agents=True,
    )

    async def execute_task(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("replacement manual pause must stop before task execution")

    workflow = RunWorkflow(
        run_id,
        AgentRunnerType.CLI_SUBPROCESS,
        {},
        callbacks=ExecutorCallbacks(
            session_factory=factory,
            create_service=create_service,
            monitor_agent_health=monitor,
            heartbeat=lambda _run_id: None,
            find_next_task=executor._find_next_task,
            broadcaster=executor._broadcaster,
            prepare_codex_config=executor._prepare_codex_config,
            execute_task=execute_task,
            attempt_store=executor._attempt_store,
        ),
    )
    running = asyncio.create_task(workflow.run())
    await asyncio.wait_for(startup_waiting.wait(), timeout=2)
    async with factory() as competitor_session:
        competitor = WorkflowService(**_make_service_args(competitor_session))
        await competitor.apply_pause_run(
            run_id,
            reason="manual_pause",
            error_detail="operator hold",
        )
    release_startup.set()
    await asyncio.wait_for(running, timeout=2)

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "manual_pause"
    assert persisted.last_error == "operator hold"
    await engine.dispose()


async def test_executor_entry_resume_preserves_replaced_pause_marker(tmp_path: Path) -> None:
    """A stale executor_not_started observation cannot resume a replacement pause."""
    engine = create_engine(str(tmp_path / "executor-entry-resume-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())
    resume_observed = asyncio.Event()
    release_resume = asyncio.Event()

    class _DelayedResumeService(WorkflowService):
        async def apply_resume_run(
            self,
            run_id: str,
            agent_runner_type: AgentRunnerType | None = None,
            agent_runner_config: dict[str, object] | None = None,
            resume_strategy: str | None = None,
            expected_pause_reason: str | None = None,
            expected_last_error: str | None = None,
        ):
            resume_observed.set()
            await release_resume.wait()
            return await super().apply_resume_run(
                run_id,
                agent_runner_type,
                agent_runner_config,
                resume_strategy,
                expected_pause_reason,
                expected_last_error,
            )

    async def create_service(session: AsyncSession) -> WorkflowService:
        return _DelayedResumeService(**_make_service_args(session))

    async def monitor(_run_id: str, _runner: object) -> None:
        await asyncio.Event().wait()

    executor = AgentRunnerExecutor(
        session_factory=factory,
        service_factory=create_service,
        spawn_agents=True,
    )

    async def execute_task(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("replacement manual pause must stop before task execution")

    workflow = RunWorkflow(
        run_id,
        AgentRunnerType.CLI_SUBPROCESS,
        {},
        callbacks=ExecutorCallbacks(
            session_factory=factory,
            create_service=create_service,
            monitor_agent_health=monitor,
            heartbeat=lambda _run_id: None,
            find_next_task=executor._find_next_task,
            broadcaster=executor._broadcaster,
            prepare_codex_config=executor._prepare_codex_config,
            execute_task=execute_task,
            attempt_store=executor._attempt_store,
        ),
    )
    running = asyncio.create_task(workflow.run())
    await asyncio.wait_for(resume_observed.wait(), timeout=2)
    async with factory() as competitor_session:
        competitor = WorkflowService(**_make_service_args(competitor_session))
        await competitor.apply_pause_run(
            run_id,
            reason="manual_pause",
            error_detail="operator hold",
        )
    release_resume.set()
    await asyncio.wait_for(running, timeout=2)

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "manual_pause"
    assert persisted.last_error == "operator hold"
    await engine.dispose()


async def test_cancelled_executor_preserves_newer_manual_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "cancelled-executor-race.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())
    loop_entered = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(**_make_service_args(session))

    async def monitor(_run_id: str, _runner: object) -> None:
        await asyncio.Event().wait()

    class _BlockingWorkflow(RunWorkflow):
        async def _run_loop(self) -> None:
            assert self._callbacks.session_factory is not None
            assert self._callbacks.create_service is not None
            async with self._callbacks.session_factory() as session:
                service = await self._callbacks.create_service(session)
                await service.apply_resume_run(self.run_id)
            loop_entered.set()
            await asyncio.Event().wait()

    workflow = _BlockingWorkflow(
        run_id,
        AgentRunnerType.CLI_SUBPROCESS,
        {},
        callbacks=ExecutorCallbacks(
            session_factory=factory,
            create_service=create_service,
            monitor_agent_health=monitor,
        ),
    )
    running = asyncio.create_task(workflow.run())
    await asyncio.wait_for(loop_entered.wait(), timeout=2)
    async with factory() as competitor_session:
        competitor = WorkflowService(**_make_service_args(competitor_session))
        await competitor.apply_pause_run(
            run_id,
            reason="manual_pause",
            error_detail="operator hold",
        )
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "manual_pause"
    assert persisted.last_error == "operator hold"
    await engine.dispose()


async def test_cancelled_active_executor_applies_server_shutdown_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "cancelled-active-executor.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())
    loop_entered = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(**_make_service_args(session))

    async def monitor(_run_id: str, _runner: object) -> None:
        await asyncio.Event().wait()

    class _BlockingWorkflow(RunWorkflow):
        async def _run_loop(self) -> None:
            assert self._callbacks.session_factory is not None
            assert self._callbacks.create_service is not None
            async with self._callbacks.session_factory() as session:
                service = await self._callbacks.create_service(session)
                await service.apply_resume_run(self.run_id)
            loop_entered.set()
            await asyncio.Event().wait()

    workflow = _BlockingWorkflow(
        run_id,
        AgentRunnerType.CLI_SUBPROCESS,
        {},
        callbacks=ExecutorCallbacks(
            session_factory=factory,
            create_service=create_service,
            monitor_agent_health=monitor,
        ),
    )
    running = asyncio.create_task(workflow.run())
    await asyncio.wait_for(loop_entered.wait(), timeout=2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "server_shutdown"
    await engine.dispose()


async def test_active_executor_exit_applies_owner_pause(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "executor-exit-active.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run_id = await _create_active_run(factory, _minimal_routine())

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(**_make_service_args(session))

    workflow = RunWorkflow(
        run_id,
        callbacks=ExecutorCallbacks(session_factory=factory, create_service=create_service),
    )
    await workflow._apply_executor_exit()

    async with factory() as verify_session:
        persisted = await RunRepository(verify_session).get(run_id)
    assert persisted.status == RunStatus.PAUSED
    assert persisted.pause_reason == "executor_exited"
    await engine.dispose()
