"""Continue a pure-kernel run through the production store, dispatcher and driver."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config.enums import AgentRunnerType
from orchestrator.db import GraphOutboxModel, create_engine, create_session_factory, init_db
from orchestrator.git import PreparedSnapshot, prepare_snapshot, publish_snapshot
from orchestrator.graph import (
    EventEnvelope,
    FakeClock,
    GraphProjection,
    SequentialIdGenerator,
    leases_view,
)
from orchestrator.graph_runtime import (
    GraphAgentFactory,
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    GraphRunLifecycleView,
    OutboxDispatcher,
    read_graph_lifecycle_view,
)
from orchestrator.runners import seed_default_agents
from orchestrator.state.factory import create_run_from_routine
from orchestrator.workflow import SignalConsumer, WorkflowService
from orchestrator.workflow.graph_driver import GraphRunDriver, GraphRunOutcome
from tests.unit.decision_plan_harness import DecisionRun
from tests.unit.graph_task_unit_harness import UnitRun
from tests.unit.test_initial_planning_decision import _decision_routine


def capture_snapshot(repo: Path, snapshot_id: str) -> PreparedSnapshot:
    """Publish the checkout's current files as one runner snapshot."""
    prepared = prepare_snapshot(repo, snapshot_id, snapshot_id=snapshot_id)
    publish_snapshot(repo, prepared)
    return prepared


@dataclass
class ResumedRun:
    run_id: str
    sessions: async_sessionmaker[AsyncSession]
    clock: FakeClock
    ids: SequentialIdGenerator
    controller: GraphController
    executor: GraphDispatchExecutor

    async def lifecycle(self) -> GraphRunLifecycleView:
        """The public status the API reports."""
        async with self.sessions() as session:
            return await read_graph_lifecycle_view(session, self.run_id)

    async def events(self) -> list[EventEnvelope]:
        async with self.sessions() as session:
            return list(await GraphEventStore(session).read_run(self.run_id))

    async def projection(self) -> GraphProjection:
        return await self.controller.read_projection(self.run_id)

    async def dispatch(self, node_id: str) -> str:
        """Lease and run exactly one node; return its execution."""
        await self.controller.handle_command(
            self.run_id,
            await self.controller.current_position(self.run_id),
            "schedule_tick",
            {
                "max_grants": 1,
                "lease_seconds": 3600,
                "base_snapshot_id": "run-baseline",
                "priorities": {node_id: 100},
            },
        )
        lease = next(
            item
            for item in leases_view(await self.projection()).values()
            if item.node_id == node_id and item.state == "active"
        )
        assert lease.execution_id is not None
        dispatcher = OutboxDispatcher(self.sessions, self.executor, self.clock)
        # The second pass delivers what the execution itself asked for.
        for _ in range(2):
            await dispatcher.dispatch_pending(run_id=self.run_id)
            await self.executor.wait_for_all()
        async with self.sessions() as session:
            rows = (await session.scalars(select(GraphOutboxModel))).all()
        undelivered = [(row.kind, row.last_error) for row in rows if row.status != "completed"]
        assert not undelivered
        return lease.execution_id

    async def drive(self) -> GraphRunOutcome:
        """Let the production driver take the run as far as it goes."""

        async def create_service(session: AsyncSession) -> WorkflowService:
            return WorkflowService(session)

        async def advance(seconds: float) -> None:
            self.clock.advance(seconds)

        def runtime(*_args: Any, **_kwargs: Any) -> tuple[GraphController, GraphDispatchExecutor]:
            return self.controller, self.executor

        outcome = await GraphRunDriver(
            self.sessions,
            create_service,
            clock=self.clock,
            id_gen=self.ids,
            runtime_builder=runtime,
            sleep=advance,
        ).run(self.run_id)
        # A blocked run is paused by the signal the driver leaves behind.
        await SignalConsumer(self.sessions, create_service)._process_run(self.run_id)
        return outcome


@asynccontextmanager
async def resumed_run(
    run: DecisionRun | UnitRun,
    tmp_path: Path,
    repo: Path,
    factory: GraphAgentFactory,
) -> AsyncGenerator[ResumedRun]:
    """Store a pure run's events, then hand it to the production runtime."""
    engine = create_engine(tmp_path / "graph.db")
    try:
        await init_db(engine)
        sessions = create_session_factory(engine)
        routine = run.routine if isinstance(run, UnitRun) else _decision_routine()
        row = create_run_from_routine(routine, repo_name=repo.name, source_branch="main")
        row.id = run.run_id
        row.worktree_path = str(repo)
        row.agent_runner_type = AgentRunnerType.CODEX_SERVER
        async with sessions() as session:
            await seed_default_agents(session)
            await WorkflowService(session).create_run(row)
        async with sessions() as session:
            await GraphEventStore(session).append_events(run.run_id, 0, run.events)
            # The pure prefix already settled every effect it asked for.
            await session.execute(update(GraphOutboxModel).values(status="completed"))
            await session.commit()
        controller = GraphController(sessions, run.clock, run.ids, auto_dispatch=False)
        yield ResumedRun(
            run_id=run.run_id,
            sessions=sessions,
            clock=run.clock,
            ids=run.ids,
            controller=controller,
            executor=GraphDispatchExecutor(
                sessions,
                controller,
                factory,
                worktree_path=repo,
                artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            ),
        )
    finally:
        await engine.dispose()
