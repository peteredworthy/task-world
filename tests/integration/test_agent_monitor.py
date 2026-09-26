"""Integration tests for AgentRunnerMonitor.on_agent_died and lock cleanup.

These tests verify side effects that require a real database:
- Run status transitions persisted to DB
- Events logged to events_v2
- Task lock release on agent death
"""

import json
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.runners import AgentRunnerMonitor
from orchestrator.config import AgentRunnerType, RunStatus, TaskStatus
from orchestrator.config.models import RequirementConfig, RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import (
    create_engine,
    create_session_factory,
    init_db,
    create_wired_event_store_v2,
    commit_with_event_outbox,
)
from orchestrator.db import RunRepository
from orchestrator.db import SqliteEventStore
from orchestrator.db.access.mutations import save_run
from orchestrator.state.factory import create_run_from_routine
from orchestrator.state.models import Run
from orchestrator.workflow.locks import InMemoryLockManager
from orchestrator.workflow import ApplyLegacyRunAction, LegacyRunAction, handle_legacy_run_action


@pytest.fixture
async def db_setup() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Create in-memory database and return session factory."""
    engine = create_engine(":memory:")
    await init_db(engine)
    session_factory = create_session_factory(engine)

    yield session_factory

    await engine.dispose()


def _create_test_run(
    run_id: str = "test-run",
    agent_runner_type: AgentRunnerType | None = None,
    agent_runner_config: dict[str, Any] | None = None,
) -> Run:
    """Create a minimal test run."""
    routine = RoutineConfig(
        id="test-routine",
        name="Test Routine",
        steps=[
            StepConfig(
                id="step1",
                title="Step 1",
                tasks=[
                    TaskConfig(
                        id="task1",
                        title="Task 1",
                        task_context="Do something",
                        requirements=[RequirementConfig(id="c1", desc="Check")],
                    )
                ],
            )
        ],
    )

    run = create_run_from_routine(
        routine=routine,
        repo_name="test-project",
        source_branch="main",
        id_generator=lambda: run_id,
    )
    run.agent_runner_type = agent_runner_type
    run.agent_runner_config = agent_runner_config or {}
    run.execution_mode = "legacy"
    return run


# ---------- on_agent_died tests ----------


@pytest.mark.asyncio
async def test_runner_loss_command_does_not_overwrite_terminal_run(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """A caller's stale old status cannot revive a completed run."""
    async with db_setup() as session:
        run = _create_test_run(run_id="terminal-command")
        run.status = RunStatus.COMPLETED
        await save_run(session, run)
        await session.commit()

    async with db_setup() as session:
        events = await handle_legacy_run_action(
            ApplyLegacyRunAction(
                run_id="terminal-command",
                action=LegacyRunAction.RUNNER_LOST,
                reason="agent_process_died",
                timestamp=datetime.now(timezone.utc),
            ),
            create_wired_event_store_v2(session),
            session,
        )
        assert events == []

    async with db_setup() as session:
        assert (await RunRepository(session).get("terminal-command")).status == RunStatus.COMPLETED
        assert await SqliteEventStore(session).get_stream("terminal-command") == []


@pytest.mark.asyncio
async def test_startup_liveness_snapshot_cannot_pause_run_completed_during_probe(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """A terminal result accepted during liveness probing wins over stale loss."""

    class CompletingMonitor(AgentRunnerMonitor):
        async def check_agent_alive(self, run: Run) -> bool:
            async with db_setup() as session:
                await handle_legacy_run_action(
                    ApplyLegacyRunAction(
                        run_id=run.id,
                        action=LegacyRunAction.COMPLETE,
                        timestamp=datetime.now(timezone.utc),
                    ),
                    create_wired_event_store_v2(session),
                    session,
                )
                await commit_with_event_outbox(session)
            return False

    async with db_setup() as session:
        run = _create_test_run(
            run_id="completed-during-probe",
            agent_runner_type=AgentRunnerType.OPENHANDS_DOCKER,
        )
        run.status = RunStatus.ACTIVE
        run.steps[0].completed = True
        run.steps[0].tasks[0].status = TaskStatus.COMPLETED
        await save_run(session, run)
        await session.commit()

    paused = await CompletingMonitor(db_setup).recover_active_runs_on_startup()
    assert paused == []
    async with db_setup() as session:
        assert (
            await RunRepository(session).get("completed-during-probe")
        ).status == RunStatus.COMPLETED
        events = await SqliteEventStore(session).get_stream("completed-during-probe")
        assert [event.event_type for event in events] == ["run_status_changed"]
        assert json.loads(events[0].payload)["new_status"] == "completed"


@pytest.mark.asyncio
async def test_on_agent_died_transitions_run_to_paused(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """When an ACTIVE run's agent dies, on_agent_died transitions it to PAUSED."""
    session_factory = db_setup
    monitor = AgentRunnerMonitor(session_factory)

    async with session_factory() as session:
        repo = RunRepository(session)
        run = _create_test_run(
            run_id="run1",
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            agent_runner_config={"pid": 12345},
        )
        run.status = RunStatus.ACTIVE
        await save_run(repo.session, run)
        await session.commit()

    await monitor.on_agent_died(
        run_id="run1",
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        exit_code=1,
        reason="agent_process_died",
    )
    assert (
        await monitor.on_agent_died(
            run_id="run1",
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            exit_code=1,
            reason="agent_process_died",
        )
        is False
    )

    async with session_factory() as session:
        repo = RunRepository(session)
        event_store = SqliteEventStore(session)
        updated_run = await repo.get("run1")
        assert updated_run.status == RunStatus.PAUSED
        assert updated_run.pause_reason == "agent_process_died"

        events = await event_store.get_stream("run1")
        assert len(events) == 2
        assert events[0].event_type == "agent_died"
        agent_died_payload = json.loads(events[0].payload)
        assert agent_died_payload["agent_runner_type"] == "cli_subprocess"
        assert agent_died_payload["exit_code"] == 1
        assert agent_died_payload["reason"] == "agent_process_died"
        assert events[1].event_type == "run_status_changed"
        status_payload = json.loads(events[1].payload)
        assert status_payload["old_status"] == "active"
        assert status_payload["new_status"] == "paused"
        assert status_payload["pause_reason"] == "agent_process_died"


@pytest.mark.asyncio
async def test_legacy_agent_monitor_cannot_pause_graph_run(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    session_factory = db_setup
    monitor = AgentRunnerMonitor(session_factory)
    async with session_factory() as session:
        run = _create_test_run(run_id="graph-monitor")
        run.execution_mode = "graph"
        run.status = RunStatus.ACTIVE
        await save_run(session, run)
        await session.commit()

    await monitor.on_agent_died(
        run_id="graph-monitor",
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        exit_code=1,
        reason="agent_process_died",
    )

    async with session_factory() as session:
        run = await RunRepository(session).get("graph-monitor")
        assert run.status == RunStatus.ACTIVE
        events = await SqliteEventStore(session).get_stream("graph-monitor")
        assert not any(event.event_type == "run_status_changed" for event in events)


@pytest.mark.asyncio
async def test_on_agent_died_ignores_non_active_run(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """on_agent_died should do nothing if run is not ACTIVE."""
    session_factory = db_setup
    monitor = AgentRunnerMonitor(session_factory)

    async with session_factory() as session:
        repo = RunRepository(session)
        run = _create_test_run(run_id="run2", agent_runner_type=AgentRunnerType.CLI_SUBPROCESS)
        run.status = RunStatus.COMPLETED
        await save_run(repo.session, run)
        await session.commit()

    await monitor.on_agent_died(
        run_id="run2",
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        exit_code=1,
    )

    async with session_factory() as session:
        repo = RunRepository(session)
        event_store = SqliteEventStore(session)
        updated_run = await repo.get("run2")
        assert updated_run.status == RunStatus.COMPLETED

        events = await event_store.get_stream("run2")
        assert len(events) == 0


# ---------- lock cleanup tests ----------


@pytest.mark.asyncio
async def test_on_agent_died_releases_building_task_lock_codex_server(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """on_agent_died releases the lock on a BUILDING task for CODEX_SERVER."""
    session_factory = db_setup
    lock_manager = InMemoryLockManager()
    monitor = AgentRunnerMonitor(session_factory, lock_manager=lock_manager)

    async with session_factory() as session:
        repo = RunRepository(session)
        run = _create_test_run(
            run_id="run-lock-cs",
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            agent_runner_config={"pid": 999999},
        )
        run.status = RunStatus.ACTIVE
        task_state = run.steps[0].tasks[0]
        task_state.status = TaskStatus.BUILDING
        await save_run(repo.session, run)
        await session.commit()

    now = datetime.now(timezone.utc)
    acquired = lock_manager.acquire(task_state.id, "default", now)
    assert acquired is True
    assert lock_manager.is_locked(task_state.id, now) is True

    await monitor.on_agent_died(
        run_id="run-lock-cs",
        agent_runner_type=AgentRunnerType.CODEX_SERVER,
        reason="local_codex_process_not_alive",
    )

    assert lock_manager.is_locked(task_state.id, datetime.now(timezone.utc)) is False


@pytest.mark.asyncio
async def test_on_agent_died_without_lock_manager_does_not_error(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """on_agent_died works correctly when no lock_manager is provided."""
    session_factory = db_setup
    monitor = AgentRunnerMonitor(session_factory)

    async with session_factory() as session:
        repo = RunRepository(session)
        run = _create_test_run(
            run_id="run-nolock",
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            agent_runner_config={"pid": 999999},
        )
        run.status = RunStatus.ACTIVE
        task_state = run.steps[0].tasks[0]
        task_state.status = TaskStatus.BUILDING
        await save_run(repo.session, run)
        await session.commit()

    await monitor.on_agent_died(
        run_id="run-nolock",
        agent_runner_type=AgentRunnerType.CODEX_SERVER,
        reason="local_codex_process_not_alive",
    )

    async with session_factory() as session:
        repo = RunRepository(session)
        updated = await repo.get("run-nolock")
        assert updated.status == RunStatus.PAUSED


@pytest.mark.asyncio
async def test_on_agent_died_does_not_release_completed_task_lock(
    db_setup: async_sessionmaker[AsyncSession],
) -> None:
    """on_agent_died only releases locks for BUILDING/VERIFYING tasks, not COMPLETED."""
    session_factory = db_setup
    lock_manager = InMemoryLockManager()
    monitor = AgentRunnerMonitor(session_factory, lock_manager=lock_manager)

    async with session_factory() as session:
        repo = RunRepository(session)
        run = _create_test_run(
            run_id="run-completed",
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            agent_runner_config={"pid": 999999},
        )
        run.status = RunStatus.ACTIVE
        task_state = run.steps[0].tasks[0]
        task_state.status = TaskStatus.COMPLETED
        await save_run(repo.session, run)
        await session.commit()

    task_id = task_state.id
    now = datetime.now(timezone.utc)
    lock_manager.acquire(task_id, "other-agent", now)
    assert lock_manager.is_locked(task_id, now) is True

    await monitor.on_agent_died(
        run_id="run-completed",
        agent_runner_type=AgentRunnerType.CODEX_SERVER,
        reason="local_codex_process_not_alive",
    )

    # Lock held by "other-agent" should be untouched (monitor only releases "default")
    assert lock_manager.is_locked(task_id, datetime.now(timezone.utc)) is True
