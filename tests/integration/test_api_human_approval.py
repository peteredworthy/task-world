"""Integration tests for human approval API endpoint."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.runners.executor import AgentRunnerExecutor
from orchestrator.api.app import create_app
from orchestrator.config import AgentRunnerType, GateType, RoutineSource, RunStatus, TaskStatus
from orchestrator.db import RunModel, SqliteEventStore, StepModel, init_db
from orchestrator.workflow import (
    InMemorySignalTransport,
    InvalidTransitionError,
    RecordStepHumanApprovalCommand,
    handle_record_step_human_approval,
)
from orchestrator.config.models import (
    GateConfig,
    RequirementConfig,
    RoutineConfig,
    StepConfig,
    TaskConfig,
)
from tests.integration.signal_helpers import DrainFn, make_drain_fn

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def app() -> AsyncGenerator[FastAPI, None]:
    """Create a test app with in-memory database."""
    signal_transport = InMemorySignalTransport()
    application = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
    )
    application.state.signal_transport = signal_transport
    await init_db(application.state.engine)
    yield application
    await application.state.engine.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    """Create a test client with in-memory database."""
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def drain(app: FastAPI) -> DrainFn:
    """Return a drain callable for the test app."""
    transport = app.state.signal_transport
    return make_drain_fn(app, transport)


@pytest.fixture
def routine_with_human_gate() -> RoutineConfig:
    """Routine with a human approval gate."""
    return RoutineConfig(
        id="test-human-gate",
        name="Test Human Gate",
        description="Test routine with human approval gate",
        steps=[
            StepConfig(
                id="S-01",
                title="First Step",
                gate=GateConfig(
                    type=GateType.HUMAN_APPROVAL,
                    approval_prompt="Please review the initial step results",
                    require_comment=True,
                ),
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Initial Task",
                        task_context="Do some initial work",
                        requirements=[
                            RequirementConfig(
                                id="R1",
                                desc="Complete initial work",
                            )
                        ],
                    )
                ],
            ),
            StepConfig(
                id="S-02",
                title="Second Step",
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Follow-up Task",
                        task_context="Do follow-up work",
                        requirements=[
                            RequirementConfig(
                                id="R1",
                                desc="Complete follow-up work",
                            )
                        ],
                    )
                ],
            ),
        ],
    )


@pytest.mark.asyncio
async def test_step_approval_command_rechecks_current_gate_before_event(
    app: FastAPI, client: AsyncClient, routine_with_human_gate: RoutineConfig
) -> None:
    created = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "repo_name": "approval-guard",
            "branch": "main",
            "routine_embedded": routine_with_human_gate.model_dump(mode="json"),
        },
    )
    assert created.status_code == 201
    run = created.json()
    future_step_id = run["steps"][1]["id"]
    async with app.state.session_factory() as session:
        store = SqliteEventStore(session)
        with pytest.raises(InvalidTransitionError, match="step is not the current gate"):
            await handle_record_step_human_approval(
                RecordStepHumanApprovalCommand(
                    run_id=run["id"],
                    step_id=future_step_id,
                    approved_by="reviewer@example.com",
                    approved_at=datetime.now(timezone.utc),
                ),
                store,
                session,
            )
        assert not [
            event
            for event in await store.get_stream(run["id"])
            if event.event_type == "step_human_approval_recorded"
        ]


@pytest.mark.asyncio
async def test_step_approval_rejects_unchanged_status_stale_step_evidence(
    app: FastAPI, client: AsyncClient, routine_with_human_gate: RoutineConfig
) -> None:
    """A completed-step competitor wins even though the run status is unchanged."""
    created = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "repo_name": "approval-evidence-race",
            "branch": "main",
            "routine_embedded": routine_with_human_gate.model_dump(mode="json"),
        },
    )
    run = created.json()
    step_id = run["steps"][0]["id"]
    stale_loaded = asyncio.Event()
    competitor_committed = asyncio.Event()

    async with (
        app.state.session_factory() as stale_session,
        app.state.session_factory() as competitor,
    ):
        stale_store = SqliteEventStore(stale_session)

        async def approve_from_stale_identity_map() -> None:
            stale_step = await stale_session.scalar(
                select(StepModel).where(StepModel.id == step_id)
            )
            assert stale_step is not None and not stale_step.completed
            stale_loaded.set()
            await competitor_committed.wait()
            with pytest.raises(InvalidTransitionError, match="stale step"):
                await handle_record_step_human_approval(
                    RecordStepHumanApprovalCommand(
                        run_id=run["id"],
                        step_id=step_id,
                        approved_by="stale-reviewer@example.com",
                        approved_at=datetime.now(timezone.utc),
                        comment="stale approval",
                    ),
                    stale_store,
                    stale_session,
                )

        async def complete_step_without_changing_run_status() -> None:
            await stale_loaded.wait()
            await competitor.execute(
                update(StepModel).where(StepModel.id == step_id).values(completed=True)
            )
            await competitor.commit()
            competitor_committed.set()

        await asyncio.gather(
            approve_from_stale_identity_map(),
            complete_step_without_changing_run_status(),
        )
        assert not [
            event
            for event in await stale_store.get_stream(run["id"])
            if event.event_type == "step_human_approval_recorded"
        ]


@pytest.mark.asyncio
async def test_step_approval_rejects_stale_pause_diagnostics(
    app: FastAPI, client: AsyncClient, routine_with_human_gate: RoutineConfig
) -> None:
    created = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "repo_name": "approval-pause-race",
            "branch": "main",
            "routine_embedded": routine_with_human_gate.model_dump(mode="json"),
            "agent_runner_type": "cli_subprocess",
        },
    )
    run = created.json()
    step_id = run["steps"][0]["id"]
    async with app.state.session_factory() as setup:
        await setup.execute(
            update(RunModel)
            .where(RunModel.id == run["id"])
            .values(
                status=RunStatus.PAUSED.value,
                pause_reason="awaiting_approval",
                last_error="gate wait",
            )
        )
        await setup.commit()

    stale_loaded = asyncio.Event()
    competitor_committed = asyncio.Event()
    async with (
        app.state.session_factory() as stale_session,
        app.state.session_factory() as competitor,
    ):
        stale_store = SqliteEventStore(stale_session)

        async def approve_stale_gate() -> None:
            stale = await stale_session.get(RunModel, run["id"])
            assert stale is not None and stale.pause_reason == "awaiting_approval"
            stale_loaded.set()
            await competitor_committed.wait()
            with pytest.raises(InvalidTransitionError, match="stale run"):
                await handle_record_step_human_approval(
                    RecordStepHumanApprovalCommand(
                        run_id=run["id"],
                        step_id=step_id,
                        approved_by="reviewer@example.com",
                        approved_at=datetime.now(timezone.utc),
                        comment="approve stale gate",
                    ),
                    stale_store,
                    stale_session,
                )

        async def replace_pause_diagnostics() -> None:
            await stale_loaded.wait()
            await competitor.execute(
                update(RunModel)
                .where(RunModel.id == run["id"])
                .values(pause_reason="manual_pause", last_error="operator hold")
            )
            await competitor.commit()
            competitor_committed.set()

        await asyncio.gather(approve_stale_gate(), replace_pause_diagnostics())


@pytest.mark.asyncio
async def test_legacy_step_approval_route_is_removed(
    app: FastAPI,
    client: AsyncClient,
    routine_with_human_gate: RoutineConfig,
) -> None:
    created = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "repo_name": "test-project",
            "branch": "main",
            "routine_embedded": routine_with_human_gate.model_dump(mode="json"),
        },
    )
    assert created.status_code == 201
    run = created.json()
    step_id = run["steps"][0]["id"]
    response = await client.post(
        f"/api/runs/{run['id']}/steps/{step_id}/approve",
        json={"approved_by": "user@example.com", "comment": "Approved"},
    )
    assert response.status_code == 404
    async with app.state.session_factory() as session:
        events = await SqliteEventStore(session).get_stream(run["id"])
    assert not any(event.event_type == "step_human_approval_recorded" for event in events)
    # Note: Currently StepSummary doesn't include human_approval field
    # We verified it works via the approval endpoint response


@pytest.mark.asyncio
async def test_direct_rest_task_start_cannot_bypass_human_gate(
    client: AsyncClient,
    drain: DrainFn,
    routine_with_human_gate: RoutineConfig,
) -> None:
    create_response = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "repo_name": "test-project",
            "branch": "main",
            "routine_embedded": routine_with_human_gate.model_dump(mode="json"),
            "agent_runner_type": "cli_subprocess",
        },
    )
    assert create_response.status_code == 201
    run = create_response.json()
    task_id = run["steps"][0]["tasks"][0]["id"]
    start = await client.post(f"/api/runs/{run['id']}/start")
    assert start.status_code == 202
    await drain(run["id"])

    response = await client.post(f"/api/runs/{run['id']}/tasks/{task_id}/start")

    assert response.status_code == 409
    assert response.json()["to_status"] == "Human approval required"
    persisted = (await client.get(f"/api/runs/{run['id']}")).json()
    assert persisted["steps"][0]["tasks"][0]["status"] == "pending"


@pytest.mark.asyncio
async def test_executor_stops_at_human_approval_gate(
    app: FastAPI,
) -> None:
    """Executor's _find_next_task returns blocked when step has unsatisfied human_approval gate."""
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    executor = AgentRunnerExecutor(
        session_factory=session_factory,
        spawn_agents=False,
    )

    # Create a run with a human_approval gate on the first step
    routine = RoutineConfig(
        id="gate-test",
        name="Gate Test",
        description="Test",
        steps=[
            StepConfig(
                id="S-01",
                title="Gated Step",
                gate=GateConfig(
                    type=GateType.HUMAN_APPROVAL,
                    approval_prompt="Please review",
                ),
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Gated Task",
                        task_context="Work that needs approval first",
                        requirements=[
                            RequirementConfig(id="R1", desc="Do something"),
                        ],
                    )
                ],
            ),
        ],
    )

    async with session_factory() as session:
        from orchestrator.db import create_wired_event_store_v2
        from orchestrator.db import RunRepository
        from orchestrator.state.factory import create_run_from_routine
        from orchestrator.workflow import LocalAutoVerifyRunner
        from orchestrator.workflow import PersistentEventEmitter
        from orchestrator.workflow.service import WorkflowService

        repo = RunRepository(session)
        event_store = create_wired_event_store_v2(session)
        emitter = PersistentEventEmitter(event_store)
        service = WorkflowService(
            session=session,
            repo=repo,
            event_store_v2=event_store,
            event_emitter=emitter,
            auto_verify_runner=LocalAutoVerifyRunner(),
        )

        run = create_run_from_routine(
            routine=routine,
            repo_name="test-project",
            source_branch="main",
            routine_source=RoutineSource.EMBEDDED,
        ).model_copy(update={"execution_mode": "legacy"})
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run = await service.create_run(run)
        await session.commit()

        # Start the run (just changes status, no agent spawned because spawn_agents=False)
        run = await service.apply_start_run(run.id)
        await session.commit()

        # Verify tasks are PENDING
        assert run.steps[0].tasks[0].status == TaskStatus.PENDING

        # The executor should detect the gate is unsatisfied
        from orchestrator.runners.executor import NoTaskReason

        task, reason = executor._find_next_task(run)
        assert task is None
        assert reason == NoTaskReason.BLOCKED_BY_GATE

        # Verify the gate helper directly
        assert executor._is_step_gate_satisfied(run, run.steps[0]) is False


@pytest.mark.asyncio
async def test_executor_proceeds_after_gate_approved(
    app: FastAPI,
) -> None:
    """After human_approval gate is satisfied, _find_next_task returns the task."""
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    executor = AgentRunnerExecutor(
        session_factory=session_factory,
        spawn_agents=False,
    )

    routine = RoutineConfig(
        id="gate-test-2",
        name="Gate Test 2",
        description="Test",
        steps=[
            StepConfig(
                id="S-01",
                title="Gated Step",
                gate=GateConfig(
                    type=GateType.HUMAN_APPROVAL,
                    approval_prompt="Please review",
                ),
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Gated Task",
                        task_context="Work that needs approval first",
                        requirements=[
                            RequirementConfig(id="R1", desc="Do something"),
                        ],
                    )
                ],
            ),
        ],
    )

    async with session_factory() as session:
        from orchestrator.db import create_wired_event_store_v2
        from orchestrator.db import RunRepository
        from orchestrator.state.factory import create_run_from_routine
        from orchestrator.state.models import HumanApproval
        from orchestrator.workflow import LocalAutoVerifyRunner
        from orchestrator.workflow import PersistentEventEmitter
        from orchestrator.workflow.service import WorkflowService

        repo = RunRepository(session)
        event_store = create_wired_event_store_v2(session)
        emitter = PersistentEventEmitter(event_store)
        service = WorkflowService(
            session=session,
            repo=repo,
            event_store_v2=event_store,
            event_emitter=emitter,
            auto_verify_runner=LocalAutoVerifyRunner(),
        )

        run = create_run_from_routine(
            routine=routine,
            repo_name="test-project",
            source_branch="main",
            routine_source=RoutineSource.EMBEDDED,
        ).model_copy(update={"execution_mode": "legacy"})
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run = await service.create_run(run)
        await session.commit()

        run = await service.apply_start_run(run.id)
        await session.commit()

        # Before approval: blocked
        from orchestrator.runners.executor import NoTaskReason

        task, reason = executor._find_next_task(run)
        assert reason == NoTaskReason.BLOCKED_BY_GATE
        assert task is None

        # Approve the step
        run.steps[0].human_approval = HumanApproval(
            approved_by="reviewer@example.com",
            approved_at=datetime.now(timezone.utc),
            comment="Approved",
        )

        # After approval: not blocked, task returned
        task, reason = executor._find_next_task(run)
        assert reason is None
        assert task is not None
        assert task.config_id == "T-01"


@pytest.mark.asyncio
async def test_step_without_gate_not_blocked(
    app: FastAPI,
) -> None:
    """Steps without a human_approval gate should not be blocked."""
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    executor = AgentRunnerExecutor(
        session_factory=session_factory,
        spawn_agents=False,
    )

    routine = RoutineConfig(
        id="no-gate-test",
        name="No Gate Test",
        description="Test",
        steps=[
            StepConfig(
                id="S-01",
                title="Normal Step",
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Normal Task",
                        task_context="Just do work",
                        requirements=[
                            RequirementConfig(id="R1", desc="Do something"),
                        ],
                    )
                ],
            ),
        ],
    )

    async with session_factory() as session:
        from orchestrator.db import create_wired_event_store_v2
        from orchestrator.db import RunRepository
        from orchestrator.state.factory import create_run_from_routine
        from orchestrator.workflow import LocalAutoVerifyRunner
        from orchestrator.workflow import PersistentEventEmitter
        from orchestrator.workflow.service import WorkflowService

        repo = RunRepository(session)
        event_store = create_wired_event_store_v2(session)
        emitter = PersistentEventEmitter(event_store)
        service = WorkflowService(
            session=session,
            repo=repo,
            event_store_v2=event_store,
            event_emitter=emitter,
            auto_verify_runner=LocalAutoVerifyRunner(),
        )

        run = create_run_from_routine(
            routine=routine,
            repo_name="test-project",
            source_branch="main",
            routine_source=RoutineSource.EMBEDDED,
        ).model_copy(update={"execution_mode": "legacy"})
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run = await service.create_run(run)
        await session.commit()

        run = await service.apply_start_run(run.id)
        await session.commit()

        # No gate - should not be blocked
        task, reason = executor._find_next_task(run)
        assert reason is None
        assert task is not None
        assert task.config_id == "T-01"


@pytest.mark.asyncio
async def test_executor_does_not_start_future_step_when_current_waiting_for_user_action(
    app: FastAPI,
) -> None:
    """Executor must not select future-step tasks while current step is blocked on clarification."""
    routine = RoutineConfig(
        id="clarification-block-test",
        name="Clarification Block Test",
        description="Test",
        steps=[
            StepConfig(
                id="S-01",
                title="Current Step",
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Current Task",
                        task_context="Needs clarification",
                        requirements=[RequirementConfig(id="R1", desc="Do something")],
                    )
                ],
            ),
            StepConfig(
                id="S-02",
                title="Future Step",
                tasks=[
                    TaskConfig(
                        id="T-01",
                        title="Future Task",
                        task_context="Should not start yet",
                        requirements=[RequirementConfig(id="R1", desc="Do next thing")],
                    )
                ],
            ),
        ],
    )

    from orchestrator.state.factory import create_run_from_routine

    run = create_run_from_routine(
        routine=routine,
        repo_name="test-project",
        source_branch="main",
        routine_source=RoutineSource.EMBEDDED,
    ).model_copy(update={"execution_mode": "legacy"})
    run.current_step_index = 0
    run.steps[0].tasks[0].status = TaskStatus.PENDING_USER_ACTION
    run.steps[1].tasks[0].status = TaskStatus.PENDING

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    executor = AgentRunnerExecutor(session_factory=session_factory, spawn_agents=False)
    from orchestrator.runners.executor import NoTaskReason

    task, reason = executor._find_next_task(run)

    assert task is None
    assert reason == NoTaskReason.PENDING_USER_ACTION
