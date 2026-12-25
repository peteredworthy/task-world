from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import hashlib
import psutil
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text as sql_text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.util import await_only

from orchestrator.graph import TASK_UNIT_UNDECIDED, task_region_id
from orchestrator.artifacts import ArtifactStore, FilesystemArtifactStore
from orchestrator.config.enums import AgentRunnerType, RunStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    EventV2Model,
    RunRepository,
    RunModel,
    create_engine,
    create_session_factory,
    init_db,
    UnsupportedPersistenceFormatError,
    create_wired_event_store_v2,
    commit_with_event_outbox,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    GraphRunOutcome,
    LEGACY_CACHE_AUTHORITY_V1,
    cache_authority_hash,
    canonicalize_cache_authority,
    leases_view,
    execution_attempts_view,
    project_graph_projection_snapshot,
    project_run_state,
    project_task_states,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    MANAGED_LEASE_TTL_SECONDS,
    read_graph_continuation_facts,
    read_graph_lifecycle_view,
    RunnerOwnedProcessRegistry,
    read_execution_budget_state,
    StaleProjectionError,
    CrashBarrierPoint,
    inspect_execution_resource_settlement,
    inspect_execution_settlement_limits,
    seed_run,
)
from orchestrator.graph_runtime.outbox import OutboxDispatcher
from orchestrator.graph_runtime.store import GraphEventStore
from orchestrator.runners import AgentRunner
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerRuntimeObservationCapability,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    SubmitCallback,
)
from orchestrator.state.factory import create_run_from_routine
from orchestrator.workflow import SignalConsumer, WorkflowService
from orchestrator.workflow import (
    EventSignalTransport,
    SignalQueue,
    WorkflowSignal,
    GraphRunnerRuntimeObserved,
    GraphRunnerResourceSettlement,
    GraphRunnerSettledProcess,
)
from orchestrator.workflow.graph_driver import (
    GraphRunDriver,
    _renew_running_leases_near_expiry,
)
from tests.git_repositories import init_repo


class FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class SequentialIds:
    def __init__(self) -> None:
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


class AgentFactory:
    def __init__(self, agents: dict[str, AgentRunner], dispatch_order: list[str]) -> None:
        self._agents = agents
        self._dispatch_order = dispatch_order

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        self._dispatch_order.append(context.node_kind)
        return self._agents[context.node_kind]


class SubmitAgent:
    def __init__(self) -> None:
        self._close_request_id: str | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="submit",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning", reason="scripted in-process runner"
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

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"scripted:{request.execution_id}",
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
        return await self._submit_and_result(on_submit)

    async def _submit_and_result(self, on_submit: SubmitCallback) -> ExecutionResult:
        self._close_request_id = None
        await on_submit()
        if self._close_request_id is not None:
            return ExecutionResult(
                success=True,
                completion_cause="terminal_answer_completed",
                completion_close_request_id=self._close_request_id,
            )
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        return None


class HoldingSubmitAgent(SubmitAgent):
    """Keep a joined in-process dispatch task live until the lease boundary."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="holding-in-process-owner",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted in-process runner remains joined by the executor",
            ),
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
        del context, on_checklist_update, on_output, on_grade, on_escalation
        self.started.set()
        await self.release.wait()
        return await self._submit_and_result(on_submit)


class NearExpiryHoldingSubmitAgent(HoldingSubmitAgent):
    """Advance an injected clock while holding the real worktree owner open."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__()
        self._clock = clock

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
        self._clock.advance(MANAGED_LEASE_TTL_SECONDS - 59)
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


class WritingSubmitAgent(SubmitAgent):
    """A real graph worker that leaves a finalization-worthy worktree change."""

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
        (Path(context.working_dir) / "graph-finalized.txt").write_text("accepted\n")
        return await self._submit_and_result(on_submit)


class FinalizationLockAgent(WritingSubmitAgent):
    """Creates a real Git write conflict only after its graph callback succeeds."""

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
        result = await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )
        (Path(context.working_dir) / ".git" / "index.lock").write_text("held by test\n")
        return result


class PlannerPatchAgent(SubmitAgent):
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
        if context.graph_patch_callback is not None:
            await context.graph_patch_callback(
                {
                    "patch_id": f"{context.node_id}-noop",
                    "base_graph_position": 0,
                    "ops": [],
                }
            )
        return await self._submit_and_result(on_submit)


class GradingAgent(SubmitAgent):
    def __init__(self, grade: str) -> None:
        self._grade = grade
        self.execution_context: ExecutionContext | None = None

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
        self.execution_context = context
        if on_grade is not None:
            await on_grade("req-1", self._grade, None)
        return await self._submit_and_result(on_submit)


class DecliningEscalationPlannerAgent(SubmitAgent):
    """An escalation planner that hands an exhausted task unit to the operator."""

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
        self._close_request_id = None
        await on_submit(
            {
                "outputs": {
                    "recovery_plan": {
                        "action": "pause",
                        "responsible_actor": "escalation_planner",
                        "graph_changes": [],
                        "reason": "Another attempt would repeat the same failure.",
                    }
                }
            }
        )
        if self._close_request_id is not None:
            return ExecutionResult(
                success=True,
                completion_cause="terminal_answer_completed",
                completion_close_request_id=self._close_request_id,
            )
        return ExecutionResult(success=True)


class CrashingOutboxDispatcher(OutboxDispatcher):
    entered = False

    async def dispatch_pending(
        self,
        limit: int | None = None,
        *,
        run_id: str | None = None,
        allowed_kinds: frozenset[str] | None = None,
    ) -> list[Any]:
        del limit, run_id, allowed_kinds
        self.entered = True
        raise RuntimeError("drive loop escaped after entry")


@pytest.fixture
async def file_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "graph-driver.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-driver",
            "name": "Graph Driver",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Touch the repo",
                            "task_context": "Produce one implementation candidate.",
                            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
                            "verifier": {
                                "rubric": [
                                    {
                                        "id": "req-1",
                                        "text": "Does the candidate satisfy req-1?",
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )


def _planner_routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-driver-planner",
            "name": "Graph Driver Planner",
            "planner_generation_budget": 1,
            "steps": [
                {"id": "plan", "kind": "planner", "title": "Plan"},
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Touch the repo",
                            "task_context": "Produce one implementation candidate.",
                            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
                            "verifier": {
                                "rubric": [
                                    {
                                        "id": "req-1",
                                        "text": "Does the candidate satisfy req-1?",
                                    }
                                ]
                            },
                        }
                    ],
                },
            ],
        }
    )


def _init_repo(path: Path) -> None:
    path.mkdir()
    init_repo(path, "# tmp repo\n")


async def _create_service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


async def _create_graph_run(
    session_factory: async_sessionmaker[AsyncSession],
    routine: RoutineConfig,
    *,
    run_id: str,
    repo: Path,
    agent_runner_type: AgentRunnerType = AgentRunnerType.CODEX_SERVER,
    agent_runner_config: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> None:
    run = create_run_from_routine(routine, repo_name=repo.name, source_branch="main")
    run.id = run_id

    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    run.config = config or {}
    run.worktree_path = str(repo)
    run.agent_runner_type = agent_runner_type
    if agent_runner_config is not None:
        run.agent_runner_config = agent_runner_config
    async with session_factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)


def _driver(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    repo: Path,
    agents: dict[str, AgentRunner],
    dispatch_order: list[str],
    dispatcher_factory: Any = None,
) -> GraphRunDriver:
    clock = FixedClock()
    ids = SequentialIds()

    async def advance_clock(seconds: float) -> None:
        clock.advance(seconds)

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        controller = GraphController(
            session_factory_arg, clock_arg, id_gen_arg, auto_dispatch=False
        )
        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            AgentFactory(agents, dispatch_order),
            worktree_path=repo,
            artifact_store=artifact_store,
        )
        return controller, executor

    return GraphRunDriver(
        session_factory,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        dispatcher_factory=dispatcher_factory,
        sleep=advance_clock,
    )


async def _events(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
):
    async with session_factory() as session:
        return await GraphEventStore(session).read_run(run_id)


async def _workflow_events(
    session_factory: async_sessionmaker[AsyncSession], run_id: str
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(EventV2Model.event_type, EventV2Model.payload)
            .where(EventV2Model.aggregate_id == run_id)
            .order_by(EventV2Model.position)
        )
    return [
        {"event_type": event_type, "payload": json.loads(payload)}
        for event_type, payload in rows.all()
    ]


def _graph_event(
    run_id: str,
    position: int,
    event_type: str,
    payload: dict[str, Any],
) -> EventEnvelope:
    from tests.unit.graph_test_utils import canonical_event_payload

    return EventEnvelope(
        event_id=f"{event_type}-{position}",
        run_id=run_id,
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(event_type, payload),
    )


async def _run_status(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
) -> RunStatus:
    async with session_factory() as session:
        return (await RunRepository(session).get(run_id)).status


async def _graph_status(session_factory: async_sessionmaker[AsyncSession], run_id: str) -> str:
    async with session_factory() as session:
        return (await read_graph_lifecycle_view(session, run_id)).status


@asynccontextmanager
async def _api(database: Path) -> AsyncGenerator[AsyncClient, None]:
    # Restart tests import this module into child processes that need no server.
    from orchestrator.api import create_app

    app = create_app(db_path=str(database))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        await app.state.engine.dispose()


_RESUMED_WITH = {"command": "claude", "model": "new-model"}


@dataclass(frozen=True)
class TwoStartRun:
    """A run resumed with another model, whose two agents then spent its two runner starts."""

    run_id: str
    repo: Path
    database: Path
    sessions: async_sessionmaker[AsyncSession]
    clock: FixedClock
    outcome: GraphRunOutcome
    dispatched: list[str]
    selected: list[tuple[AgentRunnerType, dict[str, Any] | None, str]]
    verifier_prompt: str


@pytest.fixture(scope="module")
async def driven_two_start_run(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, TwoStartRun]:
    root = tmp_path_factory.mktemp("two-start-run")
    repo = root / "repo"
    _init_repo(repo)
    database = root / "database"
    database.mkdir()
    engine = create_engine(database / "run.db")
    sessions = create_session_factory(engine)
    clock, ids, dispatched, verifier = FixedClock(), SequentialIds(), list[str](), GradingAgent("A")
    selected: list[tuple[AgentRunnerType, dict[str, Any] | None, str]] = []
    outcomes: list[GraphRunOutcome] = []
    run_id = "two-start-run"
    config = {
        "graph_execution_budget": {
            "max_runner_starts": 2,
            "max_execution_wall_seconds": 180,
            "max_run_wall_seconds": 2880,
        }
    }
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": verifier},
        dispatch_order=dispatched,
        clock=clock,
        ids=ids,
        selected=selected,
    )

    async def run_driver(received_run_id: str) -> None:
        outcomes.append(await driver.run(received_run_id))

    try:
        await init_db(engine)
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo, config=config)
        await seed_run(
            sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids, run_config=config
        )
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        for command in ("accept_run", "start"):
            await controller.handle_command(
                run_id, await controller.current_position(run_id), command
            )
        async with sessions() as session:
            await GraphRunLifecycleService(session).pause_run(run_id)
        consumer = SignalConsumer(sessions, _create_service, graph_runner=run_driver)
        await consumer._process_run(run_id)
        async with _api(database / "run.db") as client:
            resumed = await client.post(
                f"/api/runs/{run_id}/resume",
                json={"agent_runner_type": "cli_subprocess", "agent_runner_config": _RESUMED_WITH},
            )
        assert resumed.status_code == 202, resumed.text
        await consumer._process_run(run_id)
        async with asyncio.timeout(30):
            while consumer.graph_driver_ownership(run_id).owned:
                await asyncio.sleep(0.01)
    finally:
        await engine.dispose()
    (outcome,) = outcomes
    reviewed = verifier.execution_context
    prompt = reviewed.prompt if reviewed is not None else ""
    return database, TwoStartRun(
        run_id, repo, database / "run.db", sessions, clock, outcome, dispatched, selected, prompt
    )


@pytest.fixture
async def two_start_run(
    driven_two_start_run: tuple[Path, TwoStartRun], tmp_path: Path
) -> AsyncGenerator[TwoStartRun, None]:
    """The completed run on this test's own copy of its database."""
    database, run = driven_two_start_run
    shutil.copytree(database, tmp_path / "database")
    copy = tmp_path / "database" / "run.db"
    engine = create_engine(copy)
    yield replace(run, database=copy, sessions=create_session_factory(engine))
    await engine.dispose()


@pytest.mark.slow
@pytest.mark.asyncio
async def test_graph_driver_uses_graph_lifecycle_when_workflow_row_is_stale(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A runnable graph must not activate or consult the legacy run lifecycle."""
    _, session_factory = file_db
    repo = tmp_path / "repo-stale-legacy-status"
    _init_repo(repo)
    run_id = "graph-stale-legacy-status"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(session_factory, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)

    dispatch_order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
        clock=clock,
        ids=ids,
    )
    await driver.run(run_id)

    assert "worker" in dispatch_order
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT
    assert not any(
        event["event_type"] == "run_status_changed"
        for event in await _workflow_events(session_factory, run_id)
    )


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_live_execution_is_renewed_before_expiry_sweep(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Two renewals keep a live worker eligible to submit past the old two-hour limit."""
    _, session_factory = file_db
    repo = tmp_path / "repo-live-lease-boundary"
    _init_repo(repo)
    run_id = "graph-live-lease-boundary"
    clock = FixedClock()
    ids = SequentialIds()
    await _create_graph_run(
        session_factory,
        _routine(),
        run_id=run_id,
        repo=repo,
        config={"graph_execution_budget": {"max_runner_starts": 8}},
    )
    await seed_run(session_factory, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    await controller.handle_command(run_id, await controller.current_position(run_id), "accept_run")
    await controller.handle_command(run_id, await controller.current_position(run_id), "start")

    agent = HoldingSubmitAgent()
    registry = RunnerOwnedProcessRegistry()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({"worker": agent}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-live-boundary"),
        process_registry=registry,
        utcnow=clock.now,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)
    driver_release = asyncio.Event()

    async def held_driver(_run_id: str) -> None:
        await driver_release.wait()

    consumer = SignalConsumer(
        session_factory,
        _create_service,
        graph_runner=held_driver,
        graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
        graph_execution_quiescer=registry.quiesce_run,
        graph_owner_checker=registry.has_run_owners,
        liveness_clock=clock,
    )
    try:
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 30, "max_grants": 1, "base_snapshot_id": "S0"},
        )
        await dispatcher.dispatch_pending(run_id=run_id)
        await asyncio.wait_for(agent.started.wait(), timeout=1.0)

        # Dispatch acknowledgement extends the initial grant using the same
        # lease policy as the driver. Cross that real persisted deadline by 1ms.
        clock.advance(MANAGED_LEASE_TTL_SECONDS + 0.001)
        projection = project_graph_projection_snapshot(await _events(session_factory, run_id))
        assert projection.active_leases
        execution_ids = {lease.get("execution_id") for lease in projection.active_leases.values()}
        assert any(
            isinstance(execution_id, str) and executor.is_running(execution_id)
            for execution_id in execution_ids
        ), (projection.active_leases, execution_ids)
        renewed = await _renew_running_leases_near_expiry(
            run_id,
            controller,
            executor,
            projection,
            clock.now(),
        )
        assert renewed, [
            (event.event_type, event.payload)
            for event in (await _events(session_factory, run_id))[-5:]
        ]
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 3600, "max_grants": 1, "base_snapshot_id": "S0"},
        )

        boundary_events = await _events(session_factory, run_id)
        assert any(event.event_type == "lease_renewed" for event in boundary_events)
        assert not any(
            event.event_type == "node_state_changed"
            and event.payload.get("reason") == "lease_expired_without_callback"
            for event in boundary_events
        )
        clock.advance(MANAGED_LEASE_TTL_SECONDS - 10)
        assert await _renew_running_leases_near_expiry(
            run_id,
            controller,
            executor,
            project_graph_projection_snapshot(boundary_events),
            clock.now(),
        )
        clock.advance(11)
        assert await consumer.arm_graph_run(run_id)
        await asyncio.sleep(0)
        reconciled = await consumer.reconcile_graph_liveness_once()
        assert reconciled.already_owned == 1
        assert not reconciled.rearmed_run_ids
    finally:
        agent.release.set()
        await executor.wait_for_all()
        driver_release.set()
        await consumer._quiesce_graph_run(run_id)

    events = await _events(session_factory, run_id)
    assert not any(e.event_type == "runner_execution_budget_exhausted" for e in events)
    assert sum(e.event_type == "runner_submission_staged" for e in events) == 1
    (finalized,) = (e for e in events if e.event_type == "runner_execution_finalized")
    assert finalized.payload["disposition"] == "finalized_accepted"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_does_not_queue_unowned_leases_behind_worktree_lock(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-serialized-leases"
    _init_repo(repo)
    routine = RoutineConfig.model_validate(
        {
            "id": "parallel-lease-check",
            "name": "Parallel lease check",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Parallel tasks",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "First task",
                            "task_context": "Create the first artifact.",
                            "artifacts": [{"path": "docs/first.md"}],
                        },
                        {
                            "id": "task-2",
                            "title": "Second task",
                            "task_context": "Create the second artifact.",
                            "artifacts": [{"path": "docs/second.md"}],
                        },
                    ],
                }
            ],
        }
    )
    run_id = "graph-driver-serialized-leases"
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)

    driver_clock = FixedClock()
    agent = NearExpiryHoldingSubmitAgent(driver_clock)

    class RecordingController(GraphController):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.schedule_grants: list[int] = []

        async def handle_command(
            self,
            run_id: str,
            expected_position: int,
            command_type: str,
            payload: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> Any:
            if command_type == "schedule_tick" and payload is not None:
                self.schedule_grants.append(int(payload["max_grants"]))
            return await super().handle_command(
                run_id, expected_position, command_type, payload, **kwargs
            )

    controller_holder: list[RecordingController] = []

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        controller = RecordingController(
            session_factory_arg, clock_arg, id_gen_arg, auto_dispatch=False
        )
        controller_holder.append(controller)
        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}, []),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
        )
        return controller, executor

    class StartGateDispatcher(OutboxDispatcher):
        async def dispatch_pending(
            self,
            *,
            run_id: str | None = None,
            allowed_kinds: frozenset[str] | None = None,
        ) -> Any:
            result = await super().dispatch_pending(run_id=run_id, allowed_kinds=allowed_kinds)
            if not agent.started.is_set():
                await asyncio.wait_for(agent.started.wait(), timeout=3.0)
            return result

    driver = GraphRunDriver(
        session_factory,
        _create_service,
        clock=driver_clock,
        id_gen=SequentialIds(),
        runtime_builder=runtime_builder,
        dispatcher_factory=StartGateDispatcher,
    )
    drive_task = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(agent.started.wait(), timeout=3.0)
        controller = controller_holder[0]
        for _ in range(300):
            if len(controller.schedule_grants) >= 2:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError(
                "driver did not reach a second schedule tick: "
                f"grants={controller.schedule_grants}, clock={driver_clock.now()}"
            )
        assert controller.schedule_grants[:2] == [1, 0]

        await asyncio.sleep(0.05)
        events = await _events(session_factory, run_id)
        projection = project_graph_projection_snapshot(events)
        active_leases = tuple(projection.active_leases.values())
        assert len(active_leases) == 1, projection.active_leases
        assert active_leases[0]["node_id"] == "worker-step-1-task-1"
        assert projection.node_states["worker-step-1-task-2"] == "ready"
        assert not any(
            event.event_type == "node_state_changed"
            and event.payload.get("reason") == "lease_expired_without_callback"
            for event in events
        )
    finally:
        agent.release.set()
    await asyncio.wait_for(drive_task, timeout=15.0)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_driver_mismatched_cache_authority_does_not_consume_sole_grant(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A historical stale node cannot starve a second ready node on the driver tick."""
    _, session_factory = file_db
    repo = tmp_path / "repo-cache-authority-grant"
    _init_repo(repo)
    run_id = "graph-driver-cache-authority-grant"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    authority_hash = cache_authority_hash(LEGACY_CACHE_AUTHORITY_V1)
    events = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {"node_id": "routine-snapshot", "kind": "artifact", "state": "completed"},
        ),
        _graph_event(
            run_id,
            3,
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "historical-cache-authority-run",
                    "name": "Historical cache authority run",
                    "content_hash": "fixture-hash",
                    "step_count": 1,
                    "task_count": 2,
                    "cache_authority_version": "cache-authority-v1",
                    "cache_authority_preimage": canonicalize_cache_authority(
                        LEGACY_CACHE_AUTHORITY_V1
                    ),
                    "cache_authority_hash": authority_hash,
                },
            },
        ),
        _graph_event(
            run_id,
            4,
            "node_created",
            {
                "node_id": "stale-worker",
                "kind": "worker",
                "state": "ready",
                "cache_authority_hash": "stale-authority",
            },
        ),
        _graph_event(
            run_id,
            5,
            "node_created",
            {
                "node_id": "healthy-worker",
                "kind": "worker",
                "state": "ready",
                "cache_authority_hash": authority_hash,
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    scheduled = asyncio.Event()
    release_dispatch = asyncio.Event()

    class PauseAfterScheduling(OutboxDispatcher):
        async def dispatch_pending(
            self,
            limit: int | None = None,
            *,
            run_id: str | None = None,
            allowed_kinds: frozenset[str] | None = None,
        ) -> Any:
            if run_id is not None and allowed_kinds is None:
                stored = await _events(session_factory, run_id)
                if any(event.event_type == "lease_granted" for event in stored):
                    scheduled.set()
                    await release_dispatch.wait()
            return await super().dispatch_pending(
                limit=limit, run_id=run_id, allowed_kinds=allowed_kinds
            )

    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent()},
        dispatch_order=[],
        dispatcher_factory=PauseAfterScheduling,
    )
    drive_task = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(scheduled.wait(), timeout=5.0)
        persisted = await _events(session_factory, run_id)
        grants = [event for event in persisted if event.event_type == "lease_granted"]
        assert len(grants) == 1
        assert grants[0].payload["node_id"] == "healthy-worker"
        assert any(
            event.event_type == "node_deferred"
            and event.payload.get("node_id") == "stale-worker"
            and event.payload.get("reason") == "cache_authority_mismatch"
            for event in persisted
        )
    finally:
        drive_task.cancel()
        release_dispatch.set()
        with pytest.raises(asyncio.CancelledError):
            await drive_task


@pytest.mark.slow
@pytest.mark.asyncio
async def test_queued_lease_cannot_heartbeat_and_expires_before_worktree_owner_releases(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Exercise the short-TTL boundary with real SQLite, Git, and dispatch objects."""
    _, session_factory = file_db
    repo = tmp_path / "repo-queued-lease-expiry"
    _init_repo(repo)
    routine = RoutineConfig.model_validate(
        {
            "id": "parallel-lease-check",
            "name": "Parallel lease check",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Parallel tasks",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "First task",
                            "task_context": "Create the first artifact.",
                            "artifacts": [{"path": "docs/first.md"}],
                        },
                        {
                            "id": "task-2",
                            "title": "Second task",
                            "task_context": "Create the second artifact.",
                            "artifacts": [{"path": "docs/second.md"}],
                        },
                    ],
                }
            ],
        }
    )
    run_id = "graph-driver-queued-lease-expiry"
    clock = FixedClock()
    ids = SequentialIds()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    await seed_run(session_factory, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    await controller.handle_command(run_id, await controller.current_position(run_id), "accept_run")
    await controller.handle_command(run_id, await controller.current_position(run_id), "start")

    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 30, "max_grants": 10, "base_snapshot_id": "S0"},
    )
    initially_leased = tuple(leases_view(await controller.read_projection(run_id)).values())
    assert len(initially_leased) == 2

    # Before any runner starts, neither lease has a physical owner that can
    # heartbeat. Advancing the injected clock over the short deadline proves
    # queued grants really expire in the durable graph state.
    clock.advance(30.001)
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 30, "max_grants": 0, "base_snapshot_id": "S0"},
    )
    expired = leases_view(await controller.read_projection(run_id))
    assert len(expired) == 2
    assert all(lease.state == "expired" for lease in expired.values())


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_snapshot_projection_matches_full_recovery_projection(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A persisted projection must be sufficient for driver readback semantics."""
    _, session_factory = file_db
    repo = tmp_path / "repo-snapshot-readback"
    _init_repo(repo)
    run_id = "graph-driver-snapshot-readback"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("C")},
        dispatch_order=[],
    )

    await driver.run(run_id)
    events = await _events(session_factory, run_id)
    async with session_factory() as session:
        persisted_projection, tail, _ = await GraphEventStore(session).load_projection_with_tail(
            run_id
        )

    full_snapshot = project_graph_projection_snapshot(events)
    snapshot_backed = project_graph_projection_snapshot(events, projection=persisted_projection)

    assert tail == []
    assert snapshot_backed == full_snapshot
    assert await driver._read_projection(run_id) == full_snapshot


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_runs_single_worker_verifier_to_accepted(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-accepted"
    _init_repo(repo)
    run_id = "graph-driver-accepted"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    outcome = await driver.run(run_id)

    events = await _events(session_factory, run_id)
    assert dispatch_order == ["worker", "verifier"]
    assert project_task_states(events) == {task_region_id("step-1", "task-1"): "accepted"}
    assert project_run_state(events) == "completed"
    assert outcome.completed is True
    assert await _graph_status(session_factory, run_id) == "completed"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("two_start_run")
async def test_real_verifier_dispatch_excludes_builder_summary_but_retains_evidence(
    two_start_run: TwoStartRun,
) -> None:
    candidate = next(
        event.payload
        for event in await _events(two_start_run.sessions, two_start_run.run_id)
        if event.event_type == "output_record_accepted"
        and event.payload.get("schema") == "ImplementationCandidate"
    )
    summary = candidate["value"]["summary"]
    assert isinstance(summary, str) and summary
    prompt = two_start_run.verifier_prompt
    assert summary not in prompt
    assert "Requirement passes." in prompt
    assert candidate["record_id"] in prompt
    assert "Produce one implementation candidate." in prompt


async def _refuse_late_clarification(
    sessions: async_sessionmaker[AsyncSession], run_id: str
) -> None:
    """A completed graph consumes a stale automatic resume without reopening or rearming."""
    automatic_driver_runs: list[str] = []

    async def observed_driver_run(received_run_id: str) -> None:
        automatic_driver_runs.append(received_run_id)

    async with sessions() as session:
        before = await read_graph_lifecycle_view(session, run_id)
        before_events = await GraphEventStore(session).read_run(run_id)
        queue = SignalQueue(EventSignalTransport(create_wired_event_store_v2(session)))
        automatic_signal = await queue.enqueue(
            run_id,
            WorkflowSignal.RESUME,
            {
                "source": "clarification_response",
                "clarification_request_id": "answered-after-completion",
                "clarification_pause_position": 71,
                "clarification_pause_obligation_id": "signal:71",
                "expected_pause_reason": "awaiting_user_input",
            },
        )
        await commit_with_event_outbox(session)
    assert before.status == "completed"

    consumer = SignalConsumer(sessions, _create_service, graph_runner=observed_driver_run)
    await consumer._process_run(run_id)
    assert consumer.graph_driver_ownership(run_id).owned is False
    assert automatic_driver_runs == []
    async with sessions() as session:
        after = await read_graph_lifecycle_view(session, run_id)
        after_events = await GraphEventStore(session).read_run(run_id)
        facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id="answered-after-completion"
        )
        durable = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
    assert after.status == "completed"
    assert facts.resume_edge_position is None
    accepted = [
        json.loads(event.payload)
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_accepted"
    ]
    resolved = [
        json.loads(event.payload)
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_resolved"
    ]
    obligation_id = f"signal:{automatic_signal.id}"
    matching_acceptance = [item for item in accepted if item["obligation_id"] == obligation_id]
    assert len(matching_acceptance) == 1
    assert matching_acceptance[0]["signal_type"] == "resume"
    assert matching_acceptance[0]["enqueued_position"] == automatic_signal.id
    assert matching_acceptance[0]["payload"] == {
        "source": "clarification_response",
        "clarification_request_id": "answered-after-completion",
        "clarification_pause_position": 71,
        "clarification_pause_obligation_id": "signal:71",
        "expected_pause_reason": "awaiting_user_input",
    }
    matching_receipts = [item for item in resolved if item["obligation_id"] == obligation_id]
    assert [
        (item["obligation_id"], item["status"], item["last_error"]) for item in matching_receipts
    ] == [(obligation_id, "applied", None)]
    accepted_row = next(
        event
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_accepted"
        and json.loads(event.payload)["obligation_id"] == obligation_id
    )
    receipt_row = next(
        event
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_resolved"
        and json.loads(event.payload)["obligation_id"] == obligation_id
    )
    assert accepted_row.position < receipt_row.position
    assert sum(event.event_type == "run_lifecycle_changed" for event in after_events) == sum(
        event.event_type == "run_lifecycle_changed" for event in before_events
    )


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("two_start_run")
async def test_resumed_graph_runs_with_the_requested_model_and_reports_its_completion(
    two_start_run: TwoStartRun,
) -> None:
    sessions, run_id = two_start_run.sessions, two_start_run.run_id
    assert two_start_run.outcome.completed
    assert two_start_run.selected == [
        (AgentRunnerType.CLI_SUBPROCESS, _RESUMED_WITH, kind) for kind in ("worker", "verifier")
    ]
    assert two_start_run.dispatched == ["worker", "verifier"]

    async with sessions() as session:
        await session.execute(update(RunModel).where(RunModel.id == run_id).values(status="draft"))
        await session.commit()
        assert (await GraphRunLifecycleService(session).get_run(run_id)).steps == []
    async with _api(two_start_run.database) as client:
        detail = await client.get(f"/api/runs/{run_id}")
        listing = await client.get("/api/runs?limit=1000")
        digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
        retired = await client.get(f"/api/runs/{run_id}/evidence")
        rejected_pause = await client.post(f"/api/runs/{run_id}/pause")
        rejected_cancel = await client.post(f"/api/runs/{run_id}/cancel")
    payload = detail.raise_for_status().json()
    (listed,) = listing.raise_for_status().json()["runs"]
    for shown in (payload, listed):
        assert shown["status"] == "completed"
        assert shown["steps"][0]["tasks"][0]["status"] == "completed"
    assert payload["steps"][0]["completed"] is True
    assert "execution_mode" not in payload
    assert "execution_mode" not in digest.raise_for_status().json()
    assert retired.status_code == 404
    assert rejected_pause.status_code == 409
    assert rejected_cancel.status_code == 409

    await _refuse_late_clarification(sessions, run_id)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_durably_finalizes_worktree_before_completed(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """The graph kernel cannot publish COMPLETED ahead of its final worktree commit."""
    _, session_factory = file_db
    repo = tmp_path / "repo-finalization"
    _init_repo(repo)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    run_id = "graph-driver-finalization"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": WritingSubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )

    outcome = await driver.run(run_id)

    assert outcome.completed is True
    assert await _graph_status(session_factory, run_id) == "completed"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT
    workflow_events = await _workflow_events(session_factory, run_id)
    finalization = next(
        event["payload"]
        for event in workflow_events
        if event["event_type"] == "run_worktree_commit_completed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
    )
    assert finalization["task_id"] == "__run_finalization__"
    assert finalization["created_commit"] is True
    assert finalization["head_before"] != finalization["head_after"]
    assert not any(event["event_type"] == "run_status_changed" for event in workflow_events)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_finalization_rejects_commit_hook_rewriting_accepted_content(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A clean commit with hook-modified content is not the accepted graph tree."""
    _, session_factory = file_db
    repo = tmp_path / "repo-finalization-hook-rewrite"
    _init_repo(repo)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    run_id = "graph-driver-hook-rewrite"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\nprintf 'rewritten\\n' > graph-finalized.txt\ngit add graph-finalized.txt\n"
    )
    hook.chmod(0o755)
    head_before = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": WritingSubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )

    outcome = await driver.run(run_id)

    assert outcome.completed is False
    assert await _graph_status(session_factory, run_id) == "finalization_failed"
    accepted_tree = next(
        event.payload["final_tree_sha"]
        for event in reversed(await _events(session_factory, run_id))
        if event.event_type == "runner_execution_finalized"
    )
    committed_tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert committed_tree != accepted_tree
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_after == head_before
    workflow_events = await _workflow_events(session_factory, run_id)
    assert any(
        event["event_type"] == "run_worktree_commit_failed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
        for event in workflow_events
    )
    assert not any(
        event["event_type"] == "run_worktree_commit_completed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
        for event in workflow_events
    )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_finalization_retry_reuses_durable_receipt_after_crash_window(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A retry completes from the finalization receipt without a second Git outcome."""
    _, session_factory = file_db
    repo = tmp_path / "repo-finalization-retry"
    _init_repo(repo)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    run_id = "graph-driver-finalization-retry"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": WritingSubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    completed = await driver.run(run_id)
    assert completed.completed is True
    head_after_completion = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # A new driver instance sees canonical graph completion and its durable
    # Git receipt, so it returns without repeating the commit operation.
    retried = await _driver(
        session_factory,
        repo=repo,
        agents={"worker": WritingSubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    ).run(run_id)
    assert retried.completed is True
    assert await _graph_status(session_factory, run_id) == "completed"
    assert (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        == head_after_completion
    )
    workflow_events = await _workflow_events(session_factory, run_id)
    finalizations = [
        event
        for event in workflow_events
        if event["event_type"] == "run_worktree_commit_completed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
    ]
    assert len(finalizations) == 1
    assert finalizations[0]["payload"]["created_commit"] is True
    assert (
        sum(
            event["event_type"] == "run_worktree_commit_requested"
            and event["payload"]["commit_type"] == "graph_run_finalization"
            for event in workflow_events
        )
        == 1
    )
    assert not any(
        event["event_type"] == "run_worktree_commit_failed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
        for event in workflow_events
    )
    assert not any(event["event_type"] == "run_status_changed" for event in workflow_events)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_keeps_run_recoverable_when_finalization_commit_fails(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A real git finalization error is visible and cannot produce COMPLETED."""
    _, session_factory = file_db
    repo = tmp_path / "repo-finalization-failure"
    _init_repo(repo)
    run_id = "graph-driver-finalization-failure"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": FinalizationLockAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )

    outcome = await driver.run(run_id)

    assert outcome.completed is False
    assert outcome.blocked_reason is not None
    assert "finalization failed" in outcome.blocked_reason
    async with session_factory() as session:
        run = await RunRepository(session).get(run_id)
    assert run.status == RunStatus.DRAFT
    async with session_factory() as session:
        view = await read_graph_lifecycle_view(session, run_id)
    assert view.status == "finalization_failed"
    assert view.last_error is not None
    workflow_events = await _workflow_events(session_factory, run_id)
    failed = next(
        event["payload"]
        for event in workflow_events
        if event["event_type"] == "run_worktree_commit_failed"
        and event["payload"]["commit_type"] == "graph_run_finalization"
    )
    assert failed["task_id"] == "__run_finalization__"
    assert not any(
        event["event_type"] == "run_status_changed"
        and event["payload"]["new_status"] == RunStatus.COMPLETED.value
        for event in workflow_events
    )

    # Emulate a process that committed the accepted tree after the durable
    # request but died before recording its completion receipt. Recovery must
    # observe HEAD and record one receipt without running a second Git commit.
    (repo / ".git" / "index.lock").unlink()
    subprocess.run(["git", "add", "graph-finalized.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            failed["message"],
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    committed_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    # Retry through the operator-facing service signal and the real consumer.
    # The graph is already completed, so RESUME re-arms only finalization.
    async with session_factory() as session:
        await GraphRunLifecycleService(session).resume_run(run_id)
    consumer = SignalConsumer(session_factory, _create_service, graph_runner=driver.run)
    await consumer._process_run(run_id)
    owned_task = consumer._graph_driver_tasks.get(run_id)
    assert owned_task is not None
    await asyncio.wait_for(owned_task, timeout=30)
    assert await _graph_status(session_factory, run_id) == "completed"
    again = await driver.run(run_id)
    assert again.completed is True
    assert (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        == committed_head
    )
    recovered_events = await _workflow_events(session_factory, run_id)
    resume_obligations = [
        event
        for event in recovered_events
        if event["event_type"] == "graph_lifecycle_obligation_accepted"
        and event["payload"]["signal_type"] == "resume"
    ]
    assert len(resume_obligations) == 1
    assert any(
        event["event_type"] == "graph_lifecycle_obligation_resolved"
        and event["payload"]["obligation_id"] == resume_obligations[0]["payload"]["obligation_id"]
        and event["payload"]["status"] == "applied"
        for event in recovered_events
    )
    assert (
        sum(
            event["event_type"] == "run_worktree_commit_requested"
            and event["payload"].get("commit_type") == "graph_run_finalization"
            for event in recovered_events
        )
        == 1
    )
    completions = [
        event
        for event in recovered_events
        if event["event_type"] == "run_worktree_commit_completed"
        and event["payload"].get("commit_type") == "graph_run_finalization"
    ]
    assert len(completions) == 1
    assert completions[0]["payload"]["created_commit"] is True


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_self_advances_across_node_boundaries(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-self-advance"
    _init_repo(repo)
    run_id = "graph-driver-self-advance"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    await driver.run(run_id)

    assert dispatch_order == ["worker", "verifier"]


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_dispatches_final_check_after_verifier_acceptance(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-final-check"
    _init_repo(repo)
    run_id = "graph-driver-final-check"
    clock = FixedClock()
    ids = SequentialIds()
    events = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "region-implementation",
            },
        ),
        _graph_event(
            run_id,
            3,
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "candidate_id": "candidate-1",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "task_region_id": "region-implementation",
                "value": {"summary": "candidate accepted"},
            },
        ),
        _graph_event(
            run_id,
            4,
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "candidate_id": "candidate-1",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "task_region_id": "region-implementation",
            },
        ),
        _graph_event(
            run_id,
            5,
            "node_created",
            {
                "node_id": "requirement-req-1",
                "kind": "requirement",
                "state": "completed",
            },
        ),
        _graph_event(
            run_id,
            6,
            "output_record_accepted",
            {
                "record_id": "requirement-req-1",
                "record_kind": "graph_record",
                "record_type": "requirement_record",
                "producer_node_id": "requirement-req-1",
                "port": "requirement",
                "schema": "RequirementRecord",
                "value": {
                    "id": "req-1",
                    "text": "Final check requirement",
                    "source": "routine",
                },
            },
        ),
        _graph_event(
            run_id,
            7,
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "region-implementation",
            },
        ),
        _graph_event(
            run_id,
            8,
            "output_record_accepted",
            {
                "record_id": "verification-1",
                "record_kind": "verification",
                "record_type": "verification_report",
                "candidate_id": "candidate-1",
                "producer_node_id": "verifier-1",
                "port": "verification_report",
                "schema": "VerificationReport",
                "task_region_id": "region-implementation",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "req-1", "grade": "A"}],
                },
            },
        ),
        _graph_event(
            run_id,
            9,
            "verification_passed",
            {
                "node_id": "verifier-1",
                "record_id": "verification-1",
                "task_region_id": "region-implementation",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "req-1", "grade": "A"}],
                },
            },
        ),
        _graph_event(
            run_id,
            10,
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "ready",
                "task_region_id": "region-final-invariant",
                "command_definition": {"id": "final-check", "cmd": "true", "must": True},
            },
        ),
        _graph_event(
            run_id,
            11,
            "edge_created",
            {
                "edge_id": "edge-verifier-check",
                "from_node_id": "verifier-1",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
        ),
        _graph_event(
            run_id,
            12,
            "input_bound",
            {
                "edge_id": "edge-verifier-check",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "record_ids": ["verification-1"],
                "bound_at_position": 12,
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    dispatch_order: list[str] = []
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        AgentFactory({}, dispatch_order),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, clock)
    driver = GraphRunDriver(session_factory, _create_service, clock=clock, id_gen=ids)

    async def read_projection(target_run_id: str):
        return project_graph_projection_snapshot(await _events(session_factory, target_run_id))

    outcome = await driver.drive_to_quiescence(
        run_id,
        controller=controller,
        dispatcher=dispatcher,
        executor=executor,
        read_projection=read_projection,
    )

    final_events = await _events(session_factory, run_id)
    final_check_event_types = [
        event.event_type
        for event in final_events
        if event.payload.get("node_id") == "check-final"
        or event.payload.get("producer_node_id") == "check-final"
    ]
    assert dispatch_order == []
    assert "lease_granted" in final_check_event_types
    assert "callback_accepted" in final_check_event_types
    assert any(
        event.event_type == "output_record_accepted"
        and event.payload.get("producer_node_id") == "check-final"
        and event.payload.get("port") == "check_result"
        for event in final_events
    )
    assert project_task_states(final_events)["region-final-invariant"] == "accepted"
    assert outcome.completed is True
    assert outcome.blocked_reason is None


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_blocks_on_verifier_fail_without_completing(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-fail"
    _init_repo(repo)
    run_id = "graph-driver-fail"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("C")},
        dispatch_order=dispatch_order,
    )

    outcome = await driver.run(run_id)

    assert outcome.completed is False
    assert outcome.blocked_reason is not None
    assert await _graph_status(session_factory, run_id) == "stopping"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_crash_bridge_persists_pause_and_reraises(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-crash-bridge"
    _init_repo(repo)
    run_id = "graph-driver-crash-bridge"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    dispatcher: CrashingOutboxDispatcher | None = None

    def dispatcher_factory(*args: Any) -> OutboxDispatcher:
        nonlocal dispatcher
        dispatcher = CrashingOutboxDispatcher(*args)
        return dispatcher

    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
        dispatcher_factory=dispatcher_factory,
    )

    with pytest.raises(RuntimeError, match="drive loop escaped after entry"):
        await driver.run(run_id)

    assert dispatcher is not None and dispatcher.entered is True
    async with session_factory() as session:
        crashed = await RunRepository(session).get(run_id)
    assert crashed.status == RunStatus.DRAFT
    assert await _graph_status(session_factory, run_id) == "stopping"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_rejects_unsupported_graph_runner_before_seeding(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    agent_runner_type = AgentRunnerType.OPENHANDS_DOCKER
    expected_runner = "openhands_docker"
    expected_status = RunStatus.DRAFT
    _, session_factory = file_db
    repo = tmp_path / f"repo-unsupported-runner-{expected_runner}"
    _init_repo(repo)
    run_id = f"graph-driver-unsupported-runner-{expected_runner}"
    await _create_graph_run(
        session_factory,
        _routine(),
        run_id=run_id,
        repo=repo,
        agent_runner_type=agent_runner_type,
    )
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    outcome = await driver.run(run_id)
    events = await _events(session_factory, run_id)

    assert outcome.completed is False
    assert outcome.blocked_reason is not None
    assert f"unsupported runner '{expected_runner}'" in outcome.blocked_reason
    assert events == []
    assert dispatch_order == []
    assert await _run_status(session_factory, run_id) == expected_status


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_digest_and_driver_reject_codex_mcp_list_before_dispatch(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
    tmp_path: Path,
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    session_factory = app.state.session_factory
    repo = tmp_path / "repo-non-exec-codex"
    _init_repo(repo)
    run_id = "graph-driver-digest-non-exec-codex"
    await _create_graph_run(
        session_factory,
        _routine(),
        run_id=run_id,
        repo=repo,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        agent_runner_config={"command": "codex", "args": ["mcp", "list"]},
    )
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
    digest.raise_for_status()
    assert digest.json()["runner_capability_status"] == "unsupported"
    outcome = await driver.run(run_id)
    assert outcome.blocked_reason and "command 'codex'" in outcome.blocked_reason
    assert await _events(session_factory, run_id) == []
    assert dispatch_order == []
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_rejects_retired_graph_runner_before_seeding(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Historical retired runs remain readback-only and are not seeded."""
    _, session_factory = file_db
    repo = tmp_path / "repo-unsupported-runner-retired"
    _init_repo(repo)
    run_id = "graph-driver-unsupported-runner-retired"
    await _create_graph_run(
        session_factory,
        _routine(),
        run_id=run_id,
        repo=repo,
        agent_runner_type=AgentRunnerType.RETIRED,
    )
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    outcome = await driver.run(run_id)
    events = await _events(session_factory, run_id)

    assert outcome.completed is False
    assert outcome.blocked_reason is not None
    assert "unsupported runner 'retired'" in outcome.blocked_reason
    assert events == []
    assert dispatch_order == []
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_seed_is_idempotent_on_reentry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-reentry"
    _init_repo(repo)
    run_id = "graph-driver-reentry"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
    )

    await driver.run(run_id)
    events_after_first = await _events(session_factory, run_id)
    dispatches_after_first = list(dispatch_order)
    await driver.run(run_id)
    events_after_second = await _events(session_factory, run_id)

    assert len(events_after_second) >= len(events_after_first)
    assert dispatch_order == dispatches_after_first
    assert len([event for event in events_after_second if event.event_type == "graph_seeded"]) <= 1


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_planner_run_completes_only_when_no_pending_planner(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-planner"
    _init_repo(repo)
    run_id = "graph-driver-planner"
    await _create_graph_run(session_factory, _planner_routine(), run_id=run_id, repo=repo)
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={
            "planner": PlannerPatchAgent(),
            "worker": SubmitAgent(),
            "verifier": GradingAgent("A"),
        },
        dispatch_order=dispatch_order,
    )

    outcome = await driver.run(run_id)

    events = await _events(session_factory, run_id)
    assert dispatch_order == ["planner", "worker", "verifier"]
    assert project_run_state(events) == "completed"
    assert outcome.completed is True
    assert await _graph_status(session_factory, run_id) == "completed"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


async def _seed_and_force_failed_graph(
    session_factory: async_sessionmaker[AsyncSession],
    routine: RoutineConfig,
    *,
    run_id: str,
    clock: FixedClock,
    ids: SequentialIds,
) -> None:
    """Seed a graph, bring the kernel to active, then force run_state failed.

    The worker node is left schedulable (never dispatched), mirroring a run
    that failed with recovery work still outstanding.
    """
    await seed_run(
        session_factory,
        routine,
        run_id=run_id,
        clock=clock,
        id_gen=ids,
        run_config={},
    )
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        position = await controller.current_position(run_id)
        await controller.handle_command(run_id, position, command, {})
    position = await controller.current_position(run_id)
    await controller.handle_command(run_id, position, "fail", {"reason": "forced_for_test"})


def _shared_driver(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    repo: Path,
    agents: dict[str, AgentRunner],
    dispatch_order: list[str],
    clock: FixedClock,
    ids: SequentialIds,
    process_registry: RunnerOwnedProcessRegistry | None = None,
    selected: list[tuple[AgentRunnerType, dict[str, Any] | None, str]] | None = None,
) -> GraphRunDriver:
    """Like ``_driver`` but reuses an existing clock/id generator.

    A shared, monotonic id source keeps driver-appended event ids from
    colliding with the ids the caller already used to seed/force-fail the run.
    ``selected`` receives the runner and configuration each agent was created with.
    """

    async def advance_clock(seconds: float) -> None:
        clock.advance(seconds)

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        class SelectedAgentFactory(AgentFactory):
            def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
                if selected is not None:
                    selected.append((runner_type, runner_config, context.node_kind))
                return super().create_runner(context)

        controller = GraphController(
            session_factory_arg, clock_arg, id_gen_arg, auto_dispatch=False
        )
        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            SelectedAgentFactory(agents, dispatch_order),
            worktree_path=repo,
            artifact_store=artifact_store,
            process_registry=process_registry,
        )
        return controller, executor

    return GraphRunDriver(
        session_factory,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        sleep=advance_clock,
    )


async def _accept_operator_resume(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    request_id: str,
) -> None:
    """Drive the real queue/consumer boundary with a durable operator ID."""

    async def idle_graph_runner(_run_id: str) -> None:
        return

    async with session_factory() as session:
        await GraphRunLifecycleService(session).resume_run(
            run_id, resume_strategy="continue", operator_request_id=request_id
        )
    consumer = SignalConsumer(
        session_factory,
        _create_service,
        graph_runner=idle_graph_runner,
    )
    await consumer._process_run(run_id)
    await asyncio.sleep(0)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_operator_resume_reopens_failed_graph_run(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-operator-reopen"
    _init_repo(repo)
    run_id = "graph-operator-reopen"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await _seed_and_force_failed_graph(
        session_factory, routine, run_id=run_id, clock=clock, ids=ids
    )
    assert await _graph_status(session_factory, run_id) == "failed"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT

    await _accept_operator_resume(session_factory, run_id, request_id="operator-request-1")
    events = await _events(session_factory, run_id)
    assert project_run_state(events) == "resuming"
    assert (
        sum(
            event.event_type == "run_lifecycle_changed"
            and event.payload.get("from_state") == "failed"
            and event.payload.get("to_state") == "resuming"
            for event in events
        )
        == 1
    )

    dispatch_order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
        clock=clock,
        ids=ids,
    )
    await driver.run(run_id)
    assert await _graph_status(session_factory, run_id) == "completed"
    assert "worker" in dispatch_order
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.slow
@pytest.mark.asyncio
async def test_paused_graph_resume_dispatches_ready_node_before_blocking(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-paused-ready-resume"
    _init_repo(repo)
    run_id = "graph-paused-ready-resume"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await seed_run(session_factory, routine, run_id=run_id, clock=clock, id_gen=ids, run_config={})
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start", "pause", "pause"):
        position = await controller.current_position(run_id)
        await controller.handle_command(run_id, position, command, {})
    assert await _graph_status(session_factory, run_id) == "paused"

    await _accept_operator_resume(session_factory, run_id, request_id="resume-paused-1")
    dispatch_order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatch_order,
        clock=clock,
        ids=ids,
    )
    outcome = await driver.run(run_id)
    assert outcome.completed is True
    assert dispatch_order == ["worker", "verifier"]
    assert await _graph_status(session_factory, run_id) == "completed"
    assert await _run_status(session_factory, run_id) == RunStatus.DRAFT


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_does_not_reopen_failed_graph_without_operator_resume(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-no-reopen"
    _init_repo(repo)
    run_id = "graph-no-reopen"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await _seed_and_force_failed_graph(
        session_factory, routine, run_id=run_id, clock=clock, ids=ids
    )
    order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=order,
        clock=clock,
        ids=ids,
    )
    await driver.run(run_id)
    assert await _graph_status(session_factory, run_id) == "failed"
    assert order == []
    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "resuming"
        for event in await _events(session_factory, run_id)
    )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_historical_reopen_marker_does_not_authorize_failed_graph(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A pre-cutover row marker needs a fresh identified operator request."""
    _, session_factory = file_db
    repo = tmp_path / "repo-historical-marker"
    _init_repo(repo)
    run_id = "graph-historical-marker"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await _seed_and_force_failed_graph(
        session_factory, routine, run_id=run_id, clock=clock, ids=ids
    )
    async with session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.status = RunStatus.ACTIVE.value
        row.pause_reason = "graph_operator_reopen"
        await session.commit()
    async with session_factory() as session:
        historical_view = await read_graph_lifecycle_view(session, run_id)
    assert historical_view.status == "failed"
    # Canonical graph failure remains the diagnostic owner. An obsolete row
    # marker neither grants resume authority nor replaces that failure reason.
    assert historical_view.last_error == "forced_for_test"

    order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=order,
        clock=clock,
        ids=ids,
    )
    await driver.run(run_id)
    assert await _graph_status(session_factory, run_id) == "failed"
    assert order == []
    assert await _run_status(session_factory, run_id) == RunStatus.ACTIVE

    await _accept_operator_resume(session_factory, run_id, request_id="fresh-operator-retry")
    await driver.run(run_id)
    assert await _graph_status(session_factory, run_id) == "completed"
    assert "worker" in order
    assert await _run_status(session_factory, run_id) == RunStatus.ACTIVE


@pytest.mark.slow
@pytest.mark.asyncio
async def test_clarification_resume_does_not_reopen_recovered_failed_graph(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-clarif-no-reopen"
    _init_repo(repo)
    run_id = "graph-clarif-no-reopen"
    routine = _routine()
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await _seed_and_force_failed_graph(
        session_factory, routine, run_id=run_id, clock=clock, ids=ids
    )
    async with session_factory() as session:
        resumed = await GraphRunLifecycleService(session).enqueue_clarification_resume(run_id)
    assert resumed is False
    assert await _graph_status(session_factory, run_id) == "failed"
    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "resuming"
        for event in await _events(session_factory, run_id)
    )


class NoOpDispatcher:
    """Suppresses ALL outbox delivery (decision D8, chunk 6).

    In this harness a *non-managed* dispatch always concludes with
    ``agent_died`` (``dispatch.py:972-974``, ``:1011-1012``) and a *managed*
    one always routes to ``request_runner_recovery`` (the boundary path) —
    neither can produce a genuinely orphaned lease. The one production shape
    the orphan-lease sweep exists for, per its own docstring
    (``graph_driver.py:1153-1159``), is an outbox item delivered by an
    executor this driver instance does not own. The faithful way to model
    that here is to never deliver the item at all: the controller, the real
    ``GraphRunDriver``, the real ``GraphDispatchExecutor`` and the real
    projection read path all run unmodified — only this one seam (outbox
    delivery) is stubbed, so the granted lease is never acknowledged and the
    driver's own orphan-lease recovery sweep is the only thing that can ever
    conclude it.
    """

    async def dispatch_pending(
        self,
        *,
        run_id: str | None = None,
        allowed_kinds: frozenset[str] | None = None,
    ) -> None:
        del run_id, allowed_kinds

    async def earliest_pending_retry_at(self, *, run_id: str | None = None) -> datetime | None:
        del run_id
        return None


def _routine_with_retry_budget(max_attempts: int) -> RoutineConfig:
    """Same single-worker/verifier shape as ``_routine()``, but with an
    explicit compiled retry budget well above ``MAX_NODE_RECOVERIES_PER_NODE``
    (decision D9's sanctioned fallback). Without this, the kernel's own
    default ``RetryConfig.max_attempts`` (3, ``config/models.py:187``) equals
    the driver's recovery budget (also 3), and — per branch precedence
    (D5, the schedule command's recovery-terminalization branch) — the run would terminate via
    ``max_attempts_exhausted`` before the driver's ``recovery_exhausted``
    branch (chunk 3) ever fires. Bounding this node's compiled budget at 10
    guarantees the driver's smaller budget is what concludes it.
    """
    return RoutineConfig.model_validate(
        {
            "id": "graph-driver-missing-callback",
            "name": "Graph Driver Missing Callback",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Touch the repo",
                            "task_context": "Produce one implementation candidate.",
                            "retry": {"max_attempts": max_attempts},
                            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
                            "verifier": {
                                "rubric": [
                                    {
                                        "id": "req-1",
                                        "text": "Does the candidate satisfy req-1?",
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )


async def _drive_missing_callback_scenario(
    session_factory: async_sessionmaker[AsyncSession],
    repo: Path,
    run_id: str,
) -> tuple[Any, list[EventEnvelope]]:
    """Drive one real graph run, end to end, through the real
    ``GraphController``, ``GraphRunDriver``, ``GraphDispatchExecutor`` and
    projection read path, with outbox delivery suppressed (``NoOpDispatcher``,
    D8). The single compiled worker node's lease is granted and then never
    acknowledged by anyone, so it is genuinely orphaned; only the driver's
    own orphan-lease recovery sweep can conclude it. Shared by both chunk-6
    tests so the setup is not duplicated.
    """
    await _create_graph_run(
        session_factory,
        _routine_with_retry_budget(10),
        run_id=run_id,
        repo=repo,
    )
    dispatch_order: list[str] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={},
        dispatch_order=dispatch_order,
        dispatcher_factory=lambda *_args: NoOpDispatcher(),
    )
    outcome = await driver.run(run_id)
    events = await _events(session_factory, run_id)
    # Nothing was ever executed: the lease really was orphaned rather than
    # concluded by a runner that ran and then failed to call back.
    assert dispatch_order == []
    return outcome, events


@pytest.mark.slow
@pytest.mark.asyncio
async def test_missing_callback_blocks_with_a_conclusively_revoked_lease(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Scenario #9, closed end to end (facts X/Y, chunk 6).

    A missing callback that only the driver's own orphan-lease sweep can
    observe must stop at a conclusively revoked lease with a classified,
    retryable failure and paused recovery plan. It must never repeat an
    indistinguishable attempt or leave an active lease unaccounted for. This
    drives the REAL controller, kernel, driver and
    projection read path with real event-log reads on every call; no
    ``GraphProjectionSnapshot`` is constructed by hand anywhere in this test.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-missing-callback"
    _init_repo(repo)
    run_id = "graph-missing-callback"

    outcome, events = await _drive_missing_callback_scenario(session_factory, repo, run_id)

    projection = project_graph_projection_snapshot(events)
    assert projection.active_leases == {}  # criterion 3, end to end

    node_id = "worker-step-1-task-1"
    assert projection.node_states[node_id] == "blocked"

    node_failure_records = [
        event.payload["value"]
        for event in events
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
        and event.payload.get("producer_node_id") == node_id
    ]
    error_classes_seen = {value["error_class"] for value in node_failure_records}
    # Neither the compiled nor driver recovery budget authorizes an identical
    # retry. A differentiating recovery fact is required first.
    assert "max_attempts_exhausted" not in error_classes_seen
    assert "recovery_budget_exhausted" not in error_classes_seen
    recovery_required_records = [
        value
        for value in node_failure_records
        if value["error_class"] == "runtime_death_recovery_required"
    ]
    assert len(recovery_required_records) == 1
    (failure_value,) = recovery_required_records
    assert failure_value["failure_class"] == "infrastructure_failure"
    assert failure_value["retryable"] is True

    agent_died_indices = [i for i, event in enumerate(events) if event.event_type == "agent_died"]
    assert len(agent_died_indices) == 1
    died = events[agent_died_indices[0]]
    revoked_lease_id = died.payload.get("lease_id")
    trailing = events[agent_died_indices[0] + 1 : agent_died_indices[0] + 5]
    assert any(
        event.event_type == "lease_revoked" and event.payload.get("lease_id") == revoked_lease_id
        for event in trailing
    )
    assert any(
        event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "recovery_plan"
        and event.payload.get("value", {}).get("action") == "pause"
        for event in trailing
    )
    assert not any(event.event_type == "runtime_retry_scheduled" for event in events)
    assert len([event for event in events if event.event_type == "lease_granted"]) == 1

    assert outcome.completed is False
    assert outcome.blocked_reason is not None
    assert "worker-step-1-task-1=blocked" in outcome.blocked_reason
    assert "missing_required_input:candidate_under_test" in outcome.blocked_reason
    assert "active lease(s) without callback" not in (outcome.blocked_reason or "")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_missing_callback_never_pauses_with_an_active_lease(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """The negative pin (R7). Whatever the driver's exact command sequence,
    it must never leave the run row paused while the projection still shows
    an active lease, and no lease that was ever granted may be left
    unrevoked. This is the property that must survive even if a future
    change alters *how* the driver concludes.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-missing-callback-pin"
    _init_repo(repo)
    run_id = "graph-missing-callback-pin"

    _outcome, events = await _drive_missing_callback_scenario(session_factory, repo, run_id)

    granted_lease_ids = {
        event.payload["lease_id"] for event in events if event.event_type == "lease_granted"
    }
    revoked_lease_ids = {
        event.payload["lease_id"] for event in events if event.event_type == "lease_revoked"
    }
    assert granted_lease_ids  # sanity: leases really were granted along the way
    assert granted_lease_ids <= revoked_lease_ids  # none left dangling

    projection = project_graph_projection_snapshot(events)
    assert projection.active_leases == {}

    async with session_factory() as session:
        run_row = await RunRepository(session).get(run_id)
    assert run_row.status == RunStatus.DRAFT
    assert await _graph_status(session_factory, run_id) == "stopping"


@pytest.mark.graph_qualification
async def test_runner_start_ceiling_drains_the_ready_check_before_blocking_the_reviewer(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A builder's last permitted start releases both a check and a verifier."""
    _, sessions = file_db
    repo = tmp_path / "one-start"
    _init_repo(repo)
    routine = _routine().model_dump(mode="json", by_alias=True)
    routine["steps"][0]["tasks"][0]["auto_verify"] = {
        "items": [{"id": "inspect", "cmd": "cat README.md"}]
    }
    run_id = "one-start"
    await _create_graph_run(
        sessions,
        RoutineConfig.model_validate(routine),
        run_id=run_id,
        repo=repo,
        config={"graph_execution_budget": {"max_runner_starts": 1}},
    )
    dispatched: list[str] = []
    outcome = await _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=FixedClock(),
        ids=SequentialIds(),
    ).run(run_id)
    events = await _events(sessions, run_id)
    checks = [
        event.payload["value"]
        for event in events
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "check_result"
    ]
    assert len(checks) == 1, (outcome, checks)
    assert checks[0]["stdout_tail"] == "# tmp repo\n"
    assert checks[0]["exit_code"] == 0
    verifier = "verifier-step-1-task-1"
    check = "check-step-1-task-1-auto_verify-inspect"
    grants = [event for event in events if event.event_type == "lease_granted"]
    assert [e.payload["node_id"] for e in grants] == ["worker-step-1-task-1", check]
    assert {
        e.payload["node_id"]
        for e in events
        if e.event_type == "node_ready" and grants[0].position < e.position < grants[1].position
    } == {verifier, check}
    assert sum(event.event_type == "runner_baseline_recorded" for event in events) == 1
    assert dispatched == ["worker"]
    assert not project_graph_projection_snapshot(events).active_leases
    assert outcome.blocked_reason == "graph_execution_budget_exhausted: runner starts 1/1"


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_configured_runner_start_budget_blocks_seventeenth_start(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-runner-start-budget"
    _init_repo(repo)
    run_id = "graph-runner-start-budget"
    routine_data = _routine().model_dump(mode="json", by_alias=True)
    tasks: list[dict[str, Any]] = []
    for index in range(1, 18):
        tasks.append(
            {
                "id": f"task-{index}",
                "title": f"Task {index}",
                "task_context": "Produce one implementation candidate.",
                "requirements": [{"id": f"req-{index}", "desc": "Requirement passes."}],
                "verifier": {
                    "rubric": [{"id": f"req-{index}", "text": "Does this requirement pass?"}]
                },
            }
        )
    routine_data["steps"][0]["tasks"] = tasks
    routine = RoutineConfig.model_validate(routine_data)
    await _create_graph_run(
        session_factory,
        routine,
        run_id=run_id,
        repo=repo,
        config={
            "graph_execution_budget": {
                "max_runner_starts": 16,
            }
        },
    )

    dispatched: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=FixedClock(),
        ids=SequentialIds(),
    )
    outcome = await driver.run(run_id)

    events = await _events(session_factory, run_id)
    starts = sum(event.event_type == "runner_baseline_recorded" for event in events)
    assert starts == 16
    assert len(dispatched) == 16
    assert project_graph_projection_snapshot(events).active_leases == {}
    async with session_factory() as session:
        accounting = await GraphEventStore(session).run_effort_accounting(run_id)
    assert accounting.run_allowance_configured is True
    assert accounting.remaining_run_allowance == 0
    assert outcome.completed is False
    assert outcome.blocked_reason == "graph_execution_budget_exhausted: runner starts 16/16"
    async with session_factory() as session:
        run_row = await RunRepository(session).get(run_id)
    assert run_row.status == RunStatus.DRAFT
    assert await _graph_status(session_factory, run_id) == "stopping"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_invalid_graph_budget_is_refused_before_any_run_or_event_is_stored(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-invalid-graph-budget"
    _init_repo(repo)
    run_id = "invalid-graph-budget"
    with pytest.raises(UnsupportedPersistenceFormatError, match="max_runner_starts"):
        await _create_graph_run(
            session_factory,
            _routine(),
            run_id=run_id,
            repo=repo,
            config={"graph_execution_budget": {"max_runner_starts": 0}},
        )
    async with session_factory() as session:
        assert await session.get(RunModel, run_id) is None
        assert (
            await session.scalar(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
            is None
        )


async def _assert_evaluation_whole_turn_expiry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    expire_after_submit: bool,
) -> None:
    """A timely submit cannot purchase unlimited time for terminal adapter work."""
    _, sessions = file_db
    repo = tmp_path / "evaluation-deadline"
    _init_repo(repo)
    clock = FixedClock()

    class ExpiringAgent(SubmitAgent):
        async def _submit_and_result(self, on_submit: SubmitCallback) -> ExecutionResult:
            if not expire_after_submit:
                clock.advance(181)
            result = await super()._submit_and_result(on_submit)
            if expire_after_submit:
                clock.advance(181)
            return result

    run_id = f"whole-turn-expiry-{expire_after_submit}"
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=repo,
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
    outcome = await _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": ExpiringAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=dispatched,
        clock=clock,
        ids=SequentialIds(),
    ).run(run_id)
    events = await _events(sessions, run_id)
    assert not outcome.completed
    assert not any(event.event_type == "runner_execution_finalized" for event in events)
    assert dispatched == ["worker"]
    assert "graph_execution_budget_exhausted" in (outcome.blocked_reason or "")


@pytest.mark.graph_qualification
async def test_evaluation_expired_turn_cannot_submit(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    await _assert_evaluation_whole_turn_expiry(file_db, tmp_path, False)


@pytest.mark.graph_qualification
async def test_evaluation_timely_submit_cannot_finalize_after_turn_expiry(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    await _assert_evaluation_whole_turn_expiry(file_db, tmp_path, True)


@pytest.mark.graph_qualification
async def test_deadline_cancellation_joins_witness_transaction_rollback(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A second deadline cancellation cannot leave a witness writer behind."""
    engine, sessions = file_db
    repo = tmp_path / "deadline-writer-rollback"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    rollback_started = asyncio.Event()
    release_rollback = asyncio.Event()
    rollback_finished = asyncio.Event()
    witness_returned = asyncio.Event()
    owners: list[asyncio.Task[Any]] = []

    def mark_witness_write(
        connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        execution_context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO EVENTS_V2") and any(
            row.get("event_type") == "runner_completion_witnessed"
            for row in execution_context.compiled_parameters
        ):
            connection.info["deadline_witness_write"] = True

    def hold_witness_rollback(connection: Any) -> None:
        if connection.info.pop("deadline_witness_write", False):
            rollback_started.set()
            clock.advance(181)
            await_only(release_rollback.wait())
            rollback_finished.set()

    event.listen(engine.sync_engine, "before_cursor_execute", mark_witness_write)
    event.listen(engine.sync_engine, "rollback", hold_witness_rollback)

    class TrackedController(GraphController):
        async def _handle_command(
            self,
            run_id: str,
            expected_position: int,
            command_type: str,
            payload: dict[str, object] | None = None,
            *,
            context: Any = None,
            runtime_authorized: bool = False,
        ) -> Any:
            try:
                return await super()._handle_command(
                    run_id,
                    expected_position,
                    command_type,
                    payload,
                    context=context,
                    runtime_authorized=runtime_authorized,
                )
            finally:
                if command_type == "witness_runner_completion":
                    witness_returned.set()

    async def cancel_witness_before_commit(
        stage: str, _run_id: str, command_type: str, _events: tuple[EventEnvelope, ...]
    ) -> None:
        if stage == "before_commit" and command_type == "witness_runner_completion":
            owner = asyncio.current_task()
            assert owner is not None
            owners.append(owner)
            raise asyncio.CancelledError

    async def advance_clock(seconds: float) -> None:
        clock.advance(seconds)

    dispatched: list[str] = []

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        controller = TrackedController(
            session_factory_arg,
            clock_arg,
            id_gen_arg,
            auto_dispatch=False,
            command_commit_observer=cancel_witness_before_commit,
        )
        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, dispatched),
            worktree_path=repo,
            artifact_store=artifact_store,
        )
        return controller, executor

    run_id = "deadline-witness-rollback"
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=repo,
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
    driver = GraphRunDriver(
        sessions,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        sleep=advance_clock,
    )
    task = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(rollback_started.wait(), 20)

        async def wait_for_deadline_cancel() -> None:
            while not owners or not owners[0].cancelling():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_deadline_cancel(), 5)
        await asyncio.sleep(0.1)
        assert not rollback_finished.is_set()
        # A second external cancellation must not abandon the same rollback.
        owners[0].cancel()
        await asyncio.sleep(0.1)
        assert not witness_returned.is_set(), (
            "the controller must keep owning the writer until rollback completes"
        )
    finally:
        release_rollback.set()
        try:
            outcome = await asyncio.wait_for(asyncio.shield(task), 20)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine.sync_engine, "before_cursor_execute", mark_witness_write)
            event.remove(engine.sync_engine, "rollback", hold_witness_rollback)

    assert rollback_finished.is_set()
    assert not outcome.completed
    assert "graph_execution_budget_exhausted" in (outcome.blocked_reason or "")
    assert dispatched == ["worker"]
    events = await _events(sessions, run_id)
    assert not any(
        item.event_type in {"runner_completion_witnessed", "runner_execution_finalized"}
        for item in events
    )
    assert any(item.event_type == "runner_recovery_completed" for item in events)
    assert project_graph_projection_snapshot(events).active_leases == {}
    async with sessions() as session:
        stored = await create_wired_event_store_v2(session).get_stream(run_id)
    assert any(
        item.event_type == "agent_error" and "graph_execution_budget_exhausted" in item.payload
        for item in stored
    )


@pytest.mark.graph_qualification
async def test_evaluation_deadline_keeps_stubborn_child_owned_until_cancel_finishes(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "deadline-process"
    _init_repo(repo)
    clock = FixedClock()
    child_started = asyncio.Event()
    cancel_started = asyncio.Event()
    finish_cancel = asyncio.Event()
    registry = RunnerOwnedProcessRegistry()

    class StubbornChild(SubmitAgent):
        process: asyncio.subprocess.Process | None = None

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
            self.process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
            )
            assert on_agent_metadata is not None
            await on_agent_metadata({"pid": self.process.pid})
            child_started.set()
            await asyncio.shield(self.process.wait())
            return ExecutionResult(success=True)

        async def cancel(self) -> None:
            cancel_started.set()
            await finish_cancel.wait()
            assert self.process is not None
            if self.process.returncode is None:
                self.process.kill()
            await self.process.wait()

    agent = StubbornChild()
    run_id = "deadline-stubborn-child"
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=repo,
        config={
            "graph_execution_budget": {
                "max_runner_starts": 16,
                # Expire explicitly after the child is observed, rather than
                # spending the test budget on setup under parallel load.
                "max_execution_wall_seconds": 180,
                "max_executions_per_node": 1,
            }
        },
    )
    dispatched: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": agent},
        dispatch_order=dispatched,
        clock=clock,
        ids=SequentialIds(),
        process_registry=registry,
    )
    task = asyncio.create_task(driver.run(run_id))
    writer = sessions()
    try:
        await asyncio.wait_for(child_started.wait(), 10)
        # A telemetry write must never delay the physical deadline stop.
        await writer.execute(sql_text("BEGIN IMMEDIATE"))
        clock.advance(181)
        await asyncio.wait_for(cancel_started.wait(), 3)
        assert registry.has_run_owners(run_id)
        assert not task.done()
        assert agent.process is not None
        # Exact reported resources stop even while the transport cancel hook
        # and the SQLite writer are blocked. Ownership still remains fenced.
        await asyncio.wait_for(agent.process.wait(), 3)
        assert registry.has_run_owners(run_id)
        assert not task.done()
        finish_cancel.set()
        await writer.rollback()
        await writer.close()
        outcome = await asyncio.wait_for(task, 15)
        assert not outcome.completed
        assert "graph_execution_budget_exhausted" in (outcome.blocked_reason or "")
        assert not registry.has_run_owners(run_id)
        assert agent.process.returncode is not None
        assert dispatched == ["worker"]
        events = await _events(sessions, run_id)
        assert not any(event.event_type == "runner_execution_finalized" for event in events)
        assert project_graph_projection_snapshot(events).active_leases == {}
        # A failed case can be physically settled without an accepted output;
        # its separate protected product oracle must still report failure.
        stopped_projection = await GraphController(
            sessions, clock, SequentialIds(), auto_dispatch=False
        ).read_projection(run_id)
        async with sessions() as fresh_session:
            assert (
                await inspect_execution_resource_settlement(
                    fresh_session,
                    run_id=run_id,
                    projection=stopped_projection,
                )
                == ()
            )
    finally:
        finish_cancel.set()
        await writer.rollback()
        await writer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if agent.process is not None and agent.process.returncode is None:
            agent.process.kill()
            await agent.process.wait()


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("two_start_run")
async def test_evaluation_last_allowed_runner_can_finish_mechanical_finalization(
    two_start_run: TwoStartRun,
) -> None:
    assert two_start_run.outcome.completed
    assert two_start_run.dispatched == ["worker", "verifier"]
    events = await _events(two_start_run.sessions, two_start_run.run_id)
    assert sum(event.event_type == "runner_baseline_recorded" for event in events) == 2


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("two_start_run")
async def test_fresh_settlement_reader_rejects_a_surviving_exact_reported_root(
    two_start_run: TwoStartRun,
    tmp_path: Path,
) -> None:
    sessions, run_id = two_start_run.sessions, two_start_run.run_id
    assert two_start_run.outcome.completed
    clock = two_start_run.clock
    controller = GraphController(sessions, clock, SequentialIds(), auto_dispatch=False)
    projection = await controller.read_projection(run_id)
    assert RunnerOwnedProcessRegistry().run_owner_count(run_id) == 0
    async with sessions() as fresh_session:
        assert (
            await inspect_execution_resource_settlement(
                fresh_session,
                run_id=run_id,
                projection=projection,
            )
            == ()
        )
        canonical_rows = list(
            (
                await fresh_session.scalars(
                    select(EventV2Model)
                    .where(
                        EventV2Model.aggregate_id.in_((run_id, f"graph:{run_id}")),
                    )
                    .order_by(EventV2Model.position)
                )
            ).all()
        )
    # Reproduce a validly typed but prematurely emitted receipt in a separate
    # fresh event store. Graph event order is unchanged; only this ownership
    # fact moves before its exact finalization. No original history is changed.
    early_receipt = next(
        row
        for row in canonical_rows
        if row.event_type == "graph_runner_runtime_observed"
        and json.loads(row.payload).get("resource_settlement") is not None
    )
    early_execution = json.loads(early_receipt.payload)["execution_id"]
    before_finalization = next(
        row
        for row in canonical_rows
        if row.event_type == "runner_execution_finalized"
        and json.loads(row.payload)["payload"]["execution_id"] == early_execution
    )
    reordered = [row for row in canonical_rows if row.position != early_receipt.position]
    reordered.insert(reordered.index(before_finalization), early_receipt)
    early_engine = create_engine(tmp_path / "early-resource-receipt.db")
    try:
        await init_db(early_engine)
        early_sessions = create_session_factory(early_engine)
        async with early_sessions() as early_session:
            versions: dict[str, int] = {}
            for row in reordered:
                versions[row.aggregate_id] = versions.get(row.aggregate_id, 0) + 1
                early_session.add(
                    EventV2Model(
                        aggregate_id=row.aggregate_id,
                        event_type=row.event_type,
                        payload=row.payload,
                        timestamp=row.timestamp,
                        version=versions[row.aggregate_id],
                    )
                )
            await early_session.commit()
        async with early_sessions() as early_session:
            issues = await inspect_execution_resource_settlement(
                early_session,
                run_id=run_id,
                projection=projection,
            )
        assert any("settlement precedes finalized execution" in issue for issue in issues)
    finally:
        await early_engine.dispose()
    attempt = next(iter(execution_attempts_view(projection).values()))
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)"
    )
    try:
        process = psutil.Process(child.pid)
        identity = GraphRunnerSettledProcess(
            pid=child.pid,
            process_create_time=process.create_time(),
            command_sha256=hashlib.sha256("\0".join(process.cmdline()).encode()).hexdigest(),
        )
        common = {
            "timestamp": clock.now(),
            "run_id": run_id,
            "node_id": attempt.node_id,
            "execution_id": attempt.execution_id,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "runner_type": "cli_subprocess",
            **identity.model_dump(),
            "reason": "Counterexample: exact root survived a claimed release.",
        }
        async with sessions() as event_session:
            await create_wired_event_store_v2(event_session).append(
                [
                    GraphRunnerRuntimeObserved(**common, state="exact_identity_available"),
                    GraphRunnerRuntimeObserved(
                        **common,
                        state="exited",
                        resource_settlement=GraphRunnerResourceSettlement(
                            mode="reported_roots",
                            reported_roots=(identity,),
                        ),
                    ),
                ]
            )
            await commit_with_event_outbox(event_session)
        assert RunnerOwnedProcessRegistry().run_owner_count(run_id) == 0
        async with sessions() as restarted_session:
            issues = await inspect_execution_resource_settlement(
                restarted_session,
                run_id=run_id,
                projection=projection,
            )
        assert any("reported root is alive" in issue for issue in issues)
        child.kill()
        await child.wait()
        async with sessions() as restarted_session:
            assert (
                await inspect_execution_resource_settlement(
                    restarted_session,
                    run_id=run_id,
                    projection=projection,
                )
                == ()
            )
        # A safe late shutdown must be recordable as failed, while its model
        # case cannot qualify under the frozen execution deadline.
        late = GraphRunnerRuntimeObserved(
            **{**common, "timestamp": clock.now() + timedelta(seconds=181)},
            state="exited",
            resource_settlement=GraphRunnerResourceSettlement(
                mode="reported_roots",
                reported_roots=(identity,),
            ),
        )
        async with sessions() as event_session:
            await create_wired_event_store_v2(event_session).append(late)
            await commit_with_event_outbox(event_session)
        async with sessions() as fresh_session:
            assert (
                await inspect_execution_resource_settlement(
                    fresh_session,
                    run_id=run_id,
                    projection=projection,
                )
                == ()
            )
            limits = await inspect_execution_settlement_limits(
                fresh_session,
                run_id=run_id,
                projection=projection,
                batch_deadline_at=clock.now() + timedelta(seconds=14400),
            )
        assert any("cleanup exceeded its deadline" in issue for issue in limits)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.graph_qualification
async def test_evaluation_rejected_redelivery_is_free_but_valid_third_answer_is_refused(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "rejection-budget"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    agent = HoldingSubmitAgent()
    run_id = "rejected-answers-spent"
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=repo,
        config={
            "graph_execution_budget": {
                "max_runner_starts": 16,
                "max_rejected_answers": 2,
                "max_execution_rejected_answers": 2,
                "max_execution_wall_seconds": 180,
                "max_run_wall_seconds": 2880,
                "max_executions_per_node": 1,
            }
        },
    )
    dispatched: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": agent},
        dispatch_order=dispatched,
        clock=clock,
        ids=ids,
    )
    task = asyncio.create_task(driver.run(run_id))
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)

    async def issue(payload: dict[str, object]):
        for _ in range(5):
            try:
                return await controller.handle_command(
                    run_id,
                    await controller.current_position(run_id),
                    "record_decision_answer_rejection",
                    payload,
                )
            except StaleProjectionError:
                continue
        raise AssertionError("rejection command did not acquire the current head")

    try:
        await asyncio.wait_for(agent.started.wait(), 10)
        projection = await controller.read_projection(run_id)
        attempt = next(iter(execution_attempts_view(projection).values()))

        def rejection(index: int) -> dict[str, object]:
            return {
                "execution_id": attempt.execution_id,
                "node_id": attempt.node_id,
                "lease_id": attempt.lease_id,
                "lease_generation": attempt.lease_generation,
                "answer_attempt_id": f"answer-{index}",
                "delivery_id": hashlib.sha256(f"delivery-{index}".encode()).hexdigest(),
                "transport_channel": "integration-ingress",
                "transport_session_id": "one-session",
                "transport_request_id": f"request-{index}",
                "answer_sha256": hashlib.sha256(f"answer-{index}".encode()).hexdigest(),
                "failure_diagnostic": {
                    "schema_version": 1,
                    "category": "answer_validation",
                    "code": "answer.invalid",
                    "message": "Received answer does not match the contract.",
                    "next_action": "correct_answer",
                    "correction_allowed": True,
                    "protected_evidence_refs": [],
                },
            }

        first = rejection(1)
        assert [event.event_type for event in (await issue(first)).events] == [
            "decision_answer_rejected"
        ]
        assert [event.event_type for event in (await issue(rejection(2))).events] == [
            "decision_answer_rejected"
        ]
        assert (await issue(first)).events == []
        agent.release.set()
        outcome = await asyncio.wait_for(task, 15)
        assert not outcome.completed
        assert "rejected answers 2/2" in (outcome.blocked_reason or "")
        events = await _events(sessions, run_id)
        assert sum(event.event_type == "decision_answer_rejected" for event in events) == 2
        assert not any(event.event_type == "runner_submission_staged" for event in events)
        assert dispatched == ["worker"]
        # A replacement reader uses the durable counters and stop evidence.
        async with sessions() as fresh_session:
            budget = await read_execution_budget_state(
                fresh_session,
                run_id,
                execution_id=attempt.execution_id,
                node_id=attempt.node_id,
                now=clock.now(),
            )
        assert budget is not None and budget.rejected_answers == 2
        assert budget.block_reason(now=clock.now()) is not None
    finally:
        agent.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.graph_qualification
async def test_evaluation_restart_cannot_replay_one_execution_as_another_model_start(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "physical-start-redelivery"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "one-physical-start-reservation"
    policy = {
        "graph_execution_budget": {
            "max_runner_starts": 16,
            "max_executions_per_node": 1,
            "max_execution_wall_seconds": 180,
        }
    }
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo, config=policy)
    await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids, run_config=policy)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    scheduled = await controller.handle_command(
        run_id, started.projection_position, "schedule_tick", {"max_grants": 1}
    )
    item = next(row for row in scheduled.outbox_items if row.kind == "agent_dispatch")
    artifacts = FilesystemArtifactStore(tmp_path / "redelivery-artifacts")

    class CrashBeforeExecute:
        async def wait_if_armed(
            self,
            *,
            run_id: str,
            execution_id: str,
            point: CrashBarrierPoint,
            observation: Any = None,
        ) -> None:
            if point == "pre_stage":
                raise ProcessLookupError("disposable server stopped after baseline commit")

        def read_status(self) -> None:
            return None

    dispatched: list[str] = []
    first = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": SubmitAgent()}, dispatched),
        worktree_path=repo,
        artifact_store=artifacts,
        crash_barrier=CrashBeforeExecute(),
    )
    await first.dispatch(item)
    with pytest.raises(ProcessLookupError, match="disposable server stopped after baseline commit"):
        await first.wait_for_all(timeout_seconds=10)
    before = await controller.read_projection(run_id)
    original = next(iter(execution_attempts_view(before).values()))
    assert original.state == "baseline_captured"
    assert dispatched == ["worker"]
    recorded = next(
        event
        for event in await _events(sessions, run_id)
        if event.event_type == "runner_baseline_recorded"
    )
    retry_payload = {
        key: value
        for key, value in recorded.payload.items()
        if key != "execution_budget_seconds" and value is not None
    }
    retry = await first._handle_command_retry_stale(
        run_id,
        await controller.current_position(run_id),
        "record_runner_baseline",
        retry_payload,
    )
    assert retry.events == []

    restarted = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": SubmitAgent()}, dispatched),
        worktree_path=repo,
        artifact_store=artifacts,
    )
    await restarted.dispatch(item)
    await restarted.wait_for_all(timeout_seconds=10)
    assert dispatched == ["worker"]  # No second runner construction or execute call.
    events = await _events(sessions, run_id)
    assert sum(event.event_type == "runner_baseline_recorded" for event in events) == 1
    after = execution_attempts_view(await controller.read_projection(run_id))[original.execution_id]
    assert after.state == "recovered"
    assert after.retry_after_recovery is False
    assert sum(event.event_type == "runner_recovery_requested" for event in events) == 1
    assert sum(event.event_type == "runner_recovery_completed" for event in events) == 1


@pytest.mark.slow
@pytest.mark.asyncio
async def test_incompatible_saved_routine_pauses_draft_graph_run(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-invalid-saved-routine"
    _init_repo(repo)
    run_id = "invalid-saved-routine"
    routine_data = _routine().model_dump(mode="json", by_alias=True)
    routine_data["steps"][0]["condition"] = {"when": "some expression"}
    routine = RoutineConfig.model_validate(routine_data)
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)

    outcome = await _driver(session_factory, repo=repo, agents={}, dispatch_order=[]).run(run_id)

    assert outcome.completed is False
    assert "condition" in (outcome.blocked_reason or "")
    async with session_factory() as session:
        run_row = await RunRepository(session).get(run_id)
    assert run_row.status == RunStatus.DRAFT
    assert await _graph_status(session_factory, run_id) == "draft"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_pauses_with_a_typed_reason_for_an_undecided_task_unit(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A unit whose members all delivered, with nothing deciding it, breaks I3.

    The kernel decides a unit in the command that completes it, so only a
    defect leaves this state. The log here is written directly, as such a
    defect would leave it. The driver must stop under the typed reason, not a
    generic quiescence that hides the defect.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-undecided"
    _init_repo(repo)
    run_id = "graph-driver-unit-undecided"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    seeded = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {
                "node_id": "worker-unit",
                "kind": "worker",
                "state": "submitted",
                "task_region_id": "region-unit",
            },
        ),
        _graph_event(
            run_id,
            3,
            "node_created",
            {
                "node_id": "verifier-unit",
                "kind": "verifier",
                "state": "submitted",
                "task_region_id": "region-unit",
            },
        ),
        _graph_event(
            run_id,
            4,
            "task_unit_declared",
            {
                "unit_id": "region-unit",
                "task_region_id": "region-unit",
                "worker_node_id": "worker-unit",
                "evaluator_node_ids": ["verifier-unit"],
                "candidate_id_prefix": "candidate-unit-",
                "revision_budget": 3,
                "crash_budget": 3,
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, seeded)
        await session.commit()
    driver = _driver(session_factory, repo=repo, agents={}, dispatch_order=[])

    outcome = await driver.run(run_id)

    assert outcome.completed is False
    assert outcome.blocked_reason == (
        f"{TASK_UNIT_UNDECIDED}: region-unit (worker-unit at revision 1)"
    )
    async with session_factory() as session:
        pending = await EventSignalTransport(create_wired_event_store_v2(session)).pending(run_id)
    pauses = [signal for signal in pending if signal.signal_type == WorkflowSignal.PAUSE]
    assert [signal.payload["reason"] for signal in pauses] == [TASK_UNIT_UNDECIDED]


@pytest.mark.slow
@pytest.mark.asyncio
async def test_authority_denial_fails_with_causal_disposition(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-authority-denial"
    _init_repo(repo)
    run_id = "graph-authority-denial"
    await _create_graph_run(session_factory, _routine(), run_id=run_id, repo=repo)
    seeded = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {"node_id": "authority-1", "kind": "authority_request", "state": "ready"},
        ),
        _graph_event(
            run_id,
            3,
            "node_created",
            {"node_id": "worker-docs", "kind": "worker", "role": "builder", "state": "planned"},
        ),
        _graph_event(
            run_id,
            4,
            "edge_created",
            {
                "edge_id": "authority-to-worker",
                "from_node_id": "authority-1",
                "from_port": "authority_decision",
                "to_node_id": "worker-docs",
                "to_port": "authority",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "authority_decision",
                    "schema": "AuthorityDecision",
                },
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, seeded)
        await session.commit()
    controller = GraphController(session_factory, FixedClock(), SequentialIds())
    await controller.handle_command(
        run_id,
        4,
        "record_decision",
        {
            "decision_type": "authority",
            "node_id": "authority-1",
            "decision": "denied",
            "decider": {"kind": "human", "id": "operator"},
        },
    )

    outcome = await _driver(session_factory, repo=repo, agents={}, dispatch_order=[]).run(run_id)

    assert outcome.completed is False
    async with session_factory() as session:
        run_row = await RunRepository(session).get(run_id)
        events = await GraphEventStore(session).read_run(run_id)
    assert outcome.run_state == "failed"
    assert run_row.status == RunStatus.DRAFT
    assert await _graph_status(session_factory, run_id) == "failed"
    assert "authority_not_granted:authority-1" in (outcome.blocked_reason or "")
    assert not any(event.event_type == "agent_dispatch_requested" for event in events)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_driver_pauses_a_unit_run_with_a_typed_reason_when_revisions_run_out(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A task unit that spends its revisions pauses the run for the operator.

    The unit's escalation planner runs first and declines. The pause names
    the unit under `task_revision_exhausted`, not the generic `graph_blocked`
    that a quiescent graph would otherwise produce.
    """
    _, session_factory = file_db
    repo = tmp_path / "repo-unit-exhausted"
    _init_repo(repo)
    run_id = "graph-driver-unit-exhausted"
    await _create_graph_run(
        session_factory,
        _routine_with_retry_budget(1),
        run_id=run_id,
        repo=repo,
        config={"task_units": True},
    )
    dispatch_order: list[str] = []
    driver = _shared_driver(
        session_factory,
        repo=repo,
        agents={
            "worker": SubmitAgent(),
            "verifier": GradingAgent("C"),
            "oversight": DecliningEscalationPlannerAgent(),
        },
        dispatch_order=dispatch_order,
        clock=FixedClock(),
        ids=SequentialIds(),
    )

    outcome = await driver.run(run_id)

    assert outcome.completed is False
    assert dispatch_order[-1] == "oversight"
    assert (outcome.blocked_reason or "").startswith("task_revision_exhausted: ")
    # The pause is a durable signal; the signal consumer applies it.
    assert await _graph_status(session_factory, run_id) == "stopping"
    async with session_factory() as session:
        pending = await EventSignalTransport(create_wired_event_store_v2(session)).pending(run_id)
        events = await GraphEventStore(session).read_run(run_id)
    pauses = [signal for signal in pending if signal.signal_type == WorkflowSignal.PAUSE]
    assert [signal.payload["reason"] for signal in pauses] == ["task_revision_exhausted"]
    planner_states = [
        event.payload["new_state"]
        for event in events
        if event.event_type == "node_state_changed"
        and str(event.payload.get("node_id")).startswith("escalate-")
    ]
    assert planner_states[-1] == "completed"


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("two_start_run")
async def test_resume_after_clean_completion_is_idempotent_noop(
    two_start_run: TwoStartRun,
) -> None:
    """Re-arming an already-completed graph run does not re-seed or regress it."""
    sessions, run_id = two_start_run.sessions, two_start_run.run_id
    before = await _events(sessions, run_id)
    assert project_run_state(before) == "completed"
    dispatched: list[str] = []
    await _shared_driver(
        sessions,
        repo=two_start_run.repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatched,
        clock=FixedClock(),
        ids=SequentialIds(),
    ).run(run_id)

    assert dispatched == []
    assert await _events(sessions, run_id) == before
    assert await _graph_status(sessions, run_id) == "completed"
    assert await _run_status(sessions, run_id) == RunStatus.DRAFT
