"""A resume that the graph driver refuses ends paused, with the reason, and can be retried."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api import create_app, run_graph_startup_recovery_once
from orchestrator.config import RoutineConfig
from orchestrator.db import GraphOutboxModel, RunModel, init_db
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    GraphRunLifecycleService,
    GraphRunLifecycleView,
    RunnerOwnedProcessRegistry,
    read_graph_lifecycle_view,
)
from orchestrator.workflow import SignalConsumer
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    SubmitAgent,
    _create_graph_run,
    _create_service,
    _init_repo,
    _routine,
    _shared_driver,
)
from tests.integration.test_graph_runner_e2e import FixedClock, SequentialIds, _seed_active_run

pytestmark = pytest.mark.graph_qualification

RUN_ID = "refused-resume"
# The API accepts this runner. The driver cannot attach the graph tools to it.
_UNSUPPORTED = {
    "agent_runner_type": "cli_subprocess",
    "agent_runner_config": {"command": "custom-agent"},
}
_SUPPORTED = {"agent_runner_type": "codex_server", "agent_runner_config": {}}


@dataclass
class ResumableRun:
    """One paused run behind the real API, signal consumer and graph driver."""

    app: Any
    client: AsyncClient
    repo: Path
    clock: FixedClock
    ids: SequentialIds
    dispatched: list[str] = field(default_factory=list)
    consumers: list[SignalConsumer] = field(default_factory=list)

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.app.state.session_factory

    async def serve(
        self,
        *,
        graph_runner: Callable[[str], Awaitable[None]] | None = None,
        **options: Any,
    ) -> SignalConsumer:
        """Start a consumer wired like the server's; ``graph_runner`` replaces the driver."""
        registry = RunnerOwnedProcessRegistry()
        driver = _shared_driver(
            self.sessions,
            repo=self.repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=self.dispatched,
            clock=self.clock,
            ids=self.ids,
            process_registry=registry,
        )

        async def drive(run_id: str) -> None:
            await driver.run(run_id)

        consumer = SignalConsumer(
            self.sessions,
            _create_service,
            poll_interval=0.01,
            graph_runner=graph_runner or drive,
            graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
            graph_execution_quiescer=registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_semantic_workspace_reconciler=driver.reconcile_semantic_workspaces,
            graph_owner_checker=registry.has_run_owners,
            **options,
        )
        self.consumers.append(consumer)
        await consumer.start()
        return consumer

    async def view(self) -> GraphRunLifecycleView:
        async with self.sessions() as session:
            return await read_graph_lifecycle_view(session, RUN_ID)

    async def read(self) -> dict[str, Any]:
        response = await self.client.get(f"/api/runs/{RUN_ID}")
        return response.raise_for_status().json()

    async def resumed_count(self) -> int:
        async with self.sessions() as session:
            events = await GraphEventStore(session).read_run(RUN_ID)
        return sum(event.payload.get("to_state") == "resuming" for event in events)

    async def resume(self, **body: Any) -> None:
        """Resume through the API and wait until the server has left the old pause."""
        before = await self.resumed_count()
        response = await self.client.post(f"/api/runs/{RUN_ID}/resume", json=body)
        assert response.status_code == 202, response.text
        async with asyncio.timeout(15):
            while await self.resumed_count() == before:
                await asyncio.sleep(0.01)

    async def wait_for(self, state: str) -> dict[str, Any]:
        """Return the run as the API shows it once it rests in this graph state."""
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            view = await self.view()
            if view.run_state == state and not view.pending_activation and not view.pending_stop:
                return await self.read()
            await asyncio.sleep(0.01)
        raise AssertionError(f"run did not become {state}: {await self.view()}")

    async def lose_resumed_driver(self) -> None:
        """Resume the run on a server whose driver goes away without a word."""

        async def lost_driver(_run_id: str) -> None:
            return

        server = await self.serve(graph_runner=lost_driver)
        await self.resume()
        stuck = await self.wait_for("resuming")
        assert (stuck["pause_reason"], stuck["last_error"]) == (None, None)
        await server.stop()

    async def command(self, command: str, payload: dict[str, Any] | None = None) -> Any:
        controller = GraphController(self.sessions, self.clock, self.ids, auto_dispatch=False)
        return await controller.handle_command(
            RUN_ID, await controller.current_position(RUN_ID), command, payload or {}
        )

    async def resume_beside_an_unproven_worker(self) -> None:
        """Leave the run resuming with a started worker nobody can show has stopped."""
        for command in ("resume", "resume"):
            await self.command(command)
        scheduled = await self.command(
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "routine-snapshot"},
        )
        lease = next(
            event.payload for event in scheduled.events if event.event_type == "lease_granted"
        )
        await self.command(
            "acknowledge_start",
            {
                "node_id": lease["node_id"],
                "lease_id": lease["lease_id"],
                "lease_generation": lease["generation"],
                "execution_id": lease["execution_id"],
            },
        )
        async with self.sessions() as session:
            await session.execute(update(GraphOutboxModel).values(status="completed"))
            await session.commit()
        for command in ("pause", "pause", "resume"):
            await self.command(command)

    async def set_row(self, **values: Any) -> None:
        async with self.sessions() as session:
            await session.execute(update(RunModel).where(RunModel.id == RUN_ID).values(**values))
            await session.commit()


@asynccontextmanager
async def _paused_run(tmp_path: Path, routine: RoutineConfig) -> AsyncGenerator[ResumableRun]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    app = create_app(db_path=str(tmp_path / "run.db"))
    await init_db(app.state.engine)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        run = ResumableRun(app, client, repo, FixedClock(), SequentialIds())
        await _create_graph_run(run.sessions, routine, run_id=RUN_ID, repo=repo)
        await _seed_active_run(run.sessions, RUN_ID, run.clock, run.ids, routine=routine)
        for command in ("pause", "pause"):
            await run.command(command)
        yield run
        for consumer in run.consumers:
            await consumer.stop()
    await app.state.engine.dispose()


@pytest.fixture
async def paused_run(tmp_path: Path) -> AsyncGenerator[ResumableRun]:
    """A paused run with one task still to build and verify."""
    async with _paused_run(tmp_path, _routine()) as run:
        yield run


@pytest.fixture
async def paused_empty_run(tmp_path: Path) -> AsyncGenerator[ResumableRun]:
    """A paused run whose driver only has to recover, activate and finalize it."""
    empty = RoutineConfig.model_validate({"id": "empty", "name": "Empty", "steps": []})
    async with _paused_run(tmp_path, empty) as run:
        yield run


async def test_refused_resume_pauses_with_the_reason_and_can_be_resumed_once_fixed(
    paused_run: ResumableRun,
) -> None:
    await paused_run.serve()

    await paused_run.resume(**_UNSUPPORTED)
    refused = await paused_run.wait_for("paused")

    assert refused["status"] == "paused"
    assert refused["pause_reason"] == "graph_runner_unsupported"
    assert "'custom-agent'" in refused["last_error"]
    assert "resume" in refused["available_actions"]
    assert paused_run.dispatched == []

    await paused_run.resume(**_SUPPORTED)
    finished = await paused_run.wait_for("completed")
    assert finished["last_error"] is None
    assert paused_run.dispatched == ["worker", "verifier"]


async def test_resume_without_a_worktree_pauses_until_the_worktree_is_back(
    paused_empty_run: ResumableRun,
) -> None:
    await paused_empty_run.serve()
    await paused_empty_run.set_row(worktree_path=None)

    await paused_empty_run.resume()
    refused = await paused_empty_run.wait_for("paused")
    assert refused["pause_reason"] == "graph_worktree_missing"
    assert refused["last_error"] == "Graph run has no worktree"

    await paused_empty_run.set_row(worktree_path=str(paused_empty_run.repo))
    await paused_empty_run.resume()
    await paused_empty_run.wait_for("completed")


async def test_driver_crash_during_a_resume_pauses_with_the_error(
    paused_empty_run: ResumableRun,
) -> None:
    async def crashing_driver(_run_id: str) -> None:
        raise RuntimeError("driver setup failed")

    await paused_empty_run.serve(graph_runner=crashing_driver)
    await paused_empty_run.resume()

    crashed = await paused_empty_run.wait_for("paused")
    assert crashed["pause_reason"] == "graph_driver_crashed"
    assert crashed["last_error"] == "driver setup failed"


async def test_resume_beside_an_unproven_writer_shows_why_it_is_stopping(
    paused_run: ResumableRun,
) -> None:
    await paused_run.resume_beside_an_unproven_worker()
    server = await paused_run.serve()
    assert await server.arm_graph_run(RUN_ID)

    for _ in range(500):
        run = await paused_run.read()
        if run["status"] == "stopping" and run["last_error"]:
            break
        await asyncio.sleep(0.01)
    assert run["status"] == "stopping"
    assert "no durable runner ownership evidence" in run["last_error"]
    assert paused_run.dispatched == []


async def test_a_resumed_run_that_lost_its_driver_gets_another_one(
    paused_empty_run: ResumableRun,
) -> None:
    await paused_empty_run.lose_resumed_driver()

    server = await paused_empty_run.serve()
    assert (await server.reconcile_graph_liveness_once()).rearmed_run_ids == (RUN_ID,)

    await paused_empty_run.wait_for("completed")


async def test_a_resumed_run_that_keeps_losing_its_driver_is_paused(
    paused_empty_run: ResumableRun,
) -> None:
    attempts: list[str] = []

    async def lost_driver(run_id: str) -> None:
        attempts.append(run_id)

    await paused_empty_run.serve(
        graph_runner=lost_driver, graph_reconcile_interval=0.02, graph_reconcile_max_attempts=2
    )
    await paused_empty_run.resume()

    exhausted = await paused_empty_run.wait_for("paused")
    assert exhausted["pause_reason"] == "graph_driver_liveness_exhausted"
    assert "remained resuming without an owned driver" in exhausted["last_error"]
    assert len(attempts) == 3


async def test_liveness_leaves_a_resume_that_is_still_being_delivered_alone(
    paused_empty_run: ResumableRun,
) -> None:
    arming, deliver = asyncio.Event(), asyncio.Event()

    async def slow_view(_run_id: str) -> GraphRunLifecycleView:
        arming.set()
        await deliver.wait()
        return await paused_empty_run.view()

    server = await paused_empty_run.serve(graph_lifecycle_view_reader=slow_view)
    await paused_empty_run.resume()
    await asyncio.wait_for(arming.wait(), timeout=5)
    assert (await paused_empty_run.view()).run_state == "resuming"
    assert not server.graph_driver_ownership(RUN_ID).owned

    for _ in range(5):
        assert (await server.reconcile_graph_liveness_once()).graph_runs == 0

    deliver.set()
    await paused_empty_run.wait_for("completed")


async def test_liveness_leaves_a_driver_that_is_still_recovering_alone(
    paused_run: ResumableRun,
) -> None:
    release = asyncio.Event()
    drivers: list[str] = []

    async def recovering_driver(run_id: str) -> None:
        drivers.append(run_id)
        await release.wait()

    # The worker's lease expired long ago; settling it is this driver's recovery work.
    await paused_run.resume_beside_an_unproven_worker()
    server = await paused_run.serve(graph_runner=recovering_driver)
    assert await server.arm_graph_run(RUN_ID)

    for _ in range(5):
        reconciled = await server.reconcile_graph_liveness_once()
        assert reconciled.already_owned == 1
        assert reconciled.rearmed_run_ids == reconciled.pause_enqueued_run_ids == ()
    assert drivers == [RUN_ID]
    assert (await paused_run.view()).run_state == "resuming"
    release.set()
    while server.graph_driver_ownership(RUN_ID).owned:
        await asyncio.sleep(0)


async def test_a_run_left_resuming_by_an_earlier_server_is_settled_at_startup(
    paused_empty_run: ResumableRun,
) -> None:
    await paused_empty_run.lose_resumed_driver()
    await paused_empty_run.set_row(runner_type="retired")

    paused_empty_run.app.state.signal_consumer = await paused_empty_run.serve()
    await run_graph_startup_recovery_once(paused_empty_run.app)

    refused = await paused_empty_run.wait_for("paused")
    assert refused["pause_reason"] == "graph_runner_unsupported"
    assert "'retired'" in refused["last_error"]

    await paused_empty_run.resume(**_SUPPORTED)
    await paused_empty_run.wait_for("completed")


async def test_a_pending_stop_keeps_its_own_reason(paused_empty_run: ResumableRun) -> None:
    async def pause(reason: str) -> bool:
        async with paused_empty_run.sessions() as session:
            return await GraphRunLifecycleService(session).pause_undriven_run(RUN_ID, reason=reason)

    assert not await pause("already_paused")
    await paused_empty_run.lose_resumed_driver()
    assert await pause("graph_recovery_failed")
    assert not await pause("graph_driver_crashed")

    await paused_empty_run.serve()
    assert (await paused_empty_run.wait_for("paused"))["pause_reason"] == "graph_recovery_failed"
