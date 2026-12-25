"""Production driver startup preserves unclaimed dispatches and fences ambiguity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.git import publish_snapshot
from orchestrator.graph import execution_attempts_view, leases_view, node_states_view
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    recover,
    reconcile_runtime,
    seed_run,
)
from orchestrator.graph_runtime.dispatch import (
    _authority_cache_policy,
    _authority_file_state_policy,
    _capture_runner_boundary,
)
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.runners import ExecutionResult, seed_default_agents
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _events,
    _graph_event,
    _init_repo,
    _routine,
)
from tests.integration.test_graph_startup_recovery import _build_driver

pytestmark = pytest.mark.graph_qualification


async def _active_unclaimed_run(tmp_path: Path, *, max_runner_starts: int = 16):
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "startup-dispatch-ownership"
    routine = _routine()
    await _create_graph_run(
        sessions,
        routine,
        run_id=run_id,
        repo=repo,
        config={"graph_execution_budget": {"max_runner_starts": max_runner_starts}},
    )
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"max_grants": 1, "lease_seconds": 3600, "base_snapshot_id": "routine-snapshot"},
    )
    dispatch = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
    assert dispatch.status == "pending" and dispatch.attempts == 0
    return engine, sessions, repo, run_id, dispatch


async def test_driver_dispatches_exact_never_claimed_startup_intent(tmp_path: Path) -> None:
    # The run stops once the seeded dispatch has had its one start.
    engine, sessions, repo, run_id, dispatch = await _active_unclaimed_run(
        tmp_path, max_runner_starts=1
    )
    order: list[str] = []
    try:
        driver = _build_driver(
            sessions,
            repo=repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=order,
        )
        outcome = await asyncio.wait_for(driver.run(run_id), 45)
        assert order == ["worker"]
        events = await _events(sessions, run_id)
        assert [
            event.payload["execution_id"]
            for event in events
            if event.event_type == "runner_execution_finalized"
        ] == [dispatch.payload["execution_id"]]
        assert not any(
            event.event_type == "agent_died"
            and event.payload.get("execution_id") == dispatch.payload["execution_id"]
            for event in events
        )
        assert outcome.run_id == run_id
    finally:
        await engine.dispose()


async def test_driver_blocks_claimed_startup_intent_without_ownership_evidence(
    tmp_path: Path,
) -> None:
    engine, sessions, repo, run_id, dispatch = await _active_unclaimed_run(tmp_path)
    order: list[str] = []
    try:
        clock = FixedClock()
        controller = GraphController(sessions, clock, SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        claimed = await dispatcher._claim_next(1, run_id=run_id)
        assert claimed is not None and claimed.outbox_id == dispatch.outbox_id
        assert claimed.attempts == 1 and claimed.status == "dispatching"
        driver = _build_driver(
            sessions,
            repo=repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=order,
        )
        outcome = await asyncio.wait_for(driver.run(run_id), 30)
        assert "ambiguous prior dispatch" in (outcome.blocked_reason or "")
        assert not order
        projection = await controller.read_projection(run_id)
        assert leases_view(projection)[str(dispatch.payload["lease_id"])].state == "active"
        assert not any(
            event.event_type == "agent_died" for event in await _events(sessions, run_id)
        )
    finally:
        await engine.dispose()


async def test_driver_blocks_running_node_with_unclaimed_dispatch(tmp_path: Path) -> None:
    engine, sessions, repo, run_id, dispatch = await _active_unclaimed_run(tmp_path)
    order: list[str] = []
    try:
        controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
        acknowledged = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "acknowledge_start",
            {
                "node_id": dispatch.payload["node_id"],
                "lease_id": dispatch.payload["lease_id"],
                "lease_generation": dispatch.payload["generation"],
                "execution_id": dispatch.payload["execution_id"],
            },
        )
        assert not any(event.event_type == "command_rejected" for event in acknowledged.events)
        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)[str(dispatch.payload["node_id"])] == "running"
        driver = _build_driver(
            sessions,
            repo=repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=order,
        )
        outcome = await asyncio.wait_for(driver.run(run_id), 30)
        assert "ambiguous prior dispatch" in (outcome.blocked_reason or "")
        assert not order
        assert not any(
            event.event_type == "agent_died" for event in await _events(sessions, run_id)
        )
    finally:
        await engine.dispose()


async def test_reconciliation_rereads_start_ack_after_recovery_report(tmp_path: Path) -> None:
    engine, sessions, repo, run_id, dispatch = await _active_unclaimed_run(tmp_path)
    try:
        controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}, []),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        outbox = OutboxDispatcher(sessions, executor, FixedClock())
        report = await recover(sessions, outbox, run_id=run_id, defer_agent_dispatch=True)
        assert len(report.awaiting_start_ack) == 1
        result = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "acknowledge_start",
            {
                "node_id": dispatch.payload["node_id"],
                "lease_id": dispatch.payload["lease_id"],
                "lease_generation": dispatch.payload["generation"],
                "execution_id": dispatch.payload["execution_id"],
            },
        )
        assert not any(event.event_type == "command_rejected" for event in result.events)
        with pytest.raises(ProcessQuiescenceError, match="ambiguous prior dispatch"):
            await reconcile_runtime(controller, executor, report, outbox)
    finally:
        await engine.dispose()


class _StartupSibling(SubmitAgent):
    def __init__(self, controller: GraphController, run_id: str, orphan: str) -> None:
        self.controller = controller
        self.run_id = run_id
        self.orphan = orphan
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.orphan_state: str | None = None
        self.source: str | None = None

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> ExecutionResult:
        projection = await self.controller.read_projection(self.run_id)
        self.orphan_state = execution_attempts_view(projection)[self.orphan].state
        self.source = (Path(context.working_dir) / "README.md").read_text()
        self.started.set()
        await self.release.wait()
        return ExecutionResult(success=False, error="controlled startup sibling exit")


class _PriorIds:
    def __init__(self) -> None:
        self.number = 0

    def next_id(self, prefix: str = "") -> str:
        self.number += 1
        return f"{prefix}-prior-{self.number}"


async def test_driver_restores_durable_orphan_before_dispatching_sibling(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    original = (repo / "README.md").read_text()
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "startup-orphan-before-sibling"
    # The orphan and its sibling use both starts, so the run ends after the sibling.
    await _create_graph_run(
        sessions,
        _routine(),
        run_id=run_id,
        repo=repo,
        config={"graph_execution_budget": {"max_runner_starts": 2}},
    )
    async with sessions() as session:
        await seed_default_agents(session)
    common = {
        "kind": "worker",
        "role": "implementer",
        "state": "planned",
        "objective": "perform isolated work",
        "access_mode": "write",
        "effect_contract": "effectful_write",
        "acceptance": ["work is complete"],
    }
    events = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {
                **common,
                "node_id": "orphan",
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["README.md"]}],
            },
        ),
        _graph_event(
            run_id,
            3,
            "node_created",
            {
                **common,
                "node_id": "sibling",
                "resource_claims": [
                    {"mode": "write", "scope": "repo", "paths": ["sibling-output"]}
                ],
            },
        ),
    ]
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()
    clock = FixedClock()
    controller = GraphController(sessions, clock, _PriorIds(), auto_dispatch=False)
    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"max_grants": 2, "base_snapshot_id": "accepted-snapshot", "lease_seconds": 3600},
    )
    items = {
        str(item.payload["node_id"]): item
        for item in scheduled.outbox_items
        if item.kind == "agent_dispatch"
    }
    assert set(items) == {"orphan", "sibling"}
    orphan = str(items["orphan"].payload["execution_id"])
    sibling = _StartupSibling(controller, run_id, orphan)
    previous = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": sibling}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    context = await previous._build_dispatch_context(items["orphan"])
    baseline = await previous._run_worktree_boundary(
        _capture_runner_boundary,
        repo,
        _authority_file_state_policy(context),
        _authority_cache_policy(context),
        "baseline",
        snapshot_id="startup-orphan-baseline",
    )
    await previous._record_runner_baseline(context, baseline)
    await previous._run_worktree_boundary(publish_snapshot, repo, baseline.snapshot)
    await previous._record_runner_runtime_observation(
        context,
        runner_type="scripted",
        capability_mode="non_process_owning",
        identity=None,
        state="non_process_exited",
        reason="controlled prior in-process runner exited",
    )
    (repo / "README.md").write_text("unaccepted orphan change\n")
    order: list[str] = []
    driver = _build_driver(
        sessions,
        repo=repo,
        agents={"worker": sibling, "verifier": GradingAgent("A")},
        dispatch_order=order,
    )
    driver_task = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(sibling.started.wait(), 30)
        assert sibling.orphan_state == "recovered"
        assert sibling.source == original
        sibling.release.set()
        await asyncio.wait_for(asyncio.shield(driver_task), 45)
    finally:
        sibling.release.set()
        if not driver_task.done():
            driver_task.cancel()
        await asyncio.gather(driver_task, return_exceptions=True)
        await engine.dispose()
