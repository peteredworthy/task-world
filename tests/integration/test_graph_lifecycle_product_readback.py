"""Graph lifecycle readback rejects stale compatibility-row authorization."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy import select

from orchestrator.config import RoutineConfig, RunStatus
from orchestrator.db import (
    EventV2Model,
    RunModel,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.git import get_head_tree
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.workflow import (
    InvalidTransitionError,
    RunWorktreeCommitCompleted,
    SignalConsumer,
    WorkflowService,
)
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    SubmitAgent,
    _create_graph_run,
    _create_service,
    _driver,
    _init_repo,
    _routine,
    _shared_driver,
)
from tests.integration.test_graph_runner_e2e import (
    FixedClock,
    SequentialIds,
    _seed_active_run,
)
from tests.unit.graph_test_utils import canonical_event_payload


@pytest.fixture
async def graph_file_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "graph-lifecycle-product.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_accepted_graph_start_hides_duplicate_start_action_until_applied(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "accepted-start"
    _init_repo(repo)
    run_id = "accepted-start"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)

    async with sessions() as session:
        await WorkflowService(session).start_run(run_id)
    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        row = await WorkflowService(session).get_run(run_id)
    assert view.status == "draft"
    assert view.pending_activation is True
    assert view.available_actions == ()
    assert row.status == RunStatus.DRAFT
    async with sessions() as session:
        with pytest.raises(InvalidTransitionError):
            await WorkflowService(session).start_run(run_id)


@pytest.mark.asyncio
async def test_graph_start_remains_pending_while_armed_driver_has_not_started_graph(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "held-start"
    _init_repo(repo)
    run_id = "held-start"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    started = asyncio.Event()
    release = asyncio.Event()

    async def held_graph_runner(_run_id: str) -> None:
        started.set()
        await release.wait()

    consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
    async with sessions() as session:
        await WorkflowService(session).start_run(run_id)
    await consumer._process_run(run_id)
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            assert view.run_state is None
            assert view.pending_activation is True
            assert view.available_actions == ()
            with pytest.raises(InvalidTransitionError):
                await WorkflowService(session).start_run(run_id)
    finally:
        release.set()
        owned_task = consumer._graph_driver_tasks.get(run_id)
        if owned_task is not None:
            await asyncio.wait_for(owned_task, timeout=2)

    async with sessions() as session:
        undelivered = await read_graph_lifecycle_view(session, run_id)
    assert undelivered.status == "blocked"
    assert undelivered.pending_activation is True

    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    restarted = SignalConsumer(sessions, _create_service, graph_runner=driver.run)
    await restarted.start()
    try:
        resumed_task = restarted._graph_driver_tasks.get(run_id)
        assert resumed_task is not None
        await asyncio.wait_for(resumed_task, timeout=30)
        await restarted._process_run(run_id)
        async with sessions() as session:
            recovered = await read_graph_lifecycle_view(session, run_id)
        assert recovered.status == "completed", recovered
        assert recovered.pending_activation is False
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_queued_graph_start_rearms_after_seed_crash_without_accepting_pause(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "queued-start"
    _init_repo(repo)
    run_id = "queued-start"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    async with sessions() as session:
        await WorkflowService(session).start_run(run_id)
    clock, ids = FixedClock(), SequentialIds()
    await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    await controller.handle_command(run_id, await controller.current_position(run_id), "accept_run")

    async with sessions() as session:
        queued = await read_graph_lifecycle_view(session, run_id)
        assert queued.run_state == "queued"
        assert queued.status == "draft"
        assert queued.pending_activation is True
        assert queued.available_actions == ()
        with pytest.raises(InvalidTransitionError):
            await WorkflowService(session).pause_run(run_id)

    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
        clock=clock,
        ids=ids,
    )
    restarted = SignalConsumer(sessions, _create_service, graph_runner=driver.run)
    await restarted.start()
    try:
        owned_task = restarted._graph_driver_tasks.get(run_id)
        assert owned_task is not None
        await asyncio.wait_for(owned_task, timeout=30)
        await restarted._process_run(run_id)
        async with sessions() as session:
            recovered = await read_graph_lifecycle_view(session, run_id)
        assert recovered.status == "completed", recovered
        assert recovered.pending_activation is False
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_historical_active_row_without_graph_history_requires_operator_repair(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "historical-unseeded"
    _init_repo(repo)
    run_id = "historical-unseeded"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.status = RunStatus.ACTIVE.value
        row.pause_reason = "graph_operator_reopen"
        await session.commit()

    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        waited = await WorkflowService(session).wait_for_run_lifecycle(run_id, 0)
    assert view.status == "blocked"
    assert view.available_actions == ()
    assert "Canonical graph history is missing" in (view.last_error or "")
    assert waited.status == "blocked"
    assert waited.meaningful_state is True
    assert waited.terminal is False
    async with sessions() as session:
        with pytest.raises(InvalidTransitionError):
            await WorkflowService(session).start_run(run_id)


@pytest.mark.asyncio
async def test_historical_finalization_receipt_without_accepted_tree_is_not_completed(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "historical-no-tree"
    _init_repo(repo)
    run_id = "historical-no-tree"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                EventEnvelope(
                    event_id="historical-complete",
                    run_id=run_id,
                    position=-1,
                    event_type="run_lifecycle_changed",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=FakeClock().now(),
                    payload=canonical_event_payload(
                        "run_lifecycle_changed", {"to_state": "completed"}
                    ),
                )
            ],
        )
        await create_wired_event_store_v2(session).append(
            RunWorktreeCommitCompleted(
                run_id=run_id,
                task_id="__run_finalization__",
                worktree_path=str(repo),
                commit_type="graph_run_finalization",
                message="Historical graph finalization",
                accepted_tree_sha=None,
            )
        )
        await commit_with_event_outbox(session)

    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
    assert view.run_state == "completed"
    assert view.status == "blocked"
    assert view.finalization_receipt is False
    assert "lacks accepted-tree evidence" in (view.last_error or "")
    assert "manual repair" in (view.last_error or "")
    assert view.available_actions == ()


@pytest.mark.asyncio
async def test_empty_graph_commits_initial_accepted_tree_once_across_restart(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "empty-graph"
    _init_repo(repo)
    (repo / "preexisting.txt").write_text("Accepted before graph start\n")
    run_id = "empty-graph"
    routine = RoutineConfig.model_validate(
        {"id": "empty-graph", "name": "Empty graph", "steps": []}
    )
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    driver = _driver(sessions, repo=repo, agents={}, dispatch_order=[])

    first = await driver.run(run_id)
    assert first.completed is True, first
    second = await driver.run(run_id)
    assert second.completed is True, second
    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        row = await WorkflowService(session).get_run(run_id)
        events = (
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        ).all()
    baseline = [e for e in events if e.event_type == "graph_finalization_baseline_accepted"]
    receipts = [e for e in events if e.event_type == "run_worktree_commit_completed"]
    assert view.status == "completed"
    assert row.status == RunStatus.DRAFT
    assert len(baseline) == 1
    assert len(receipts) == 1
    accepted_tree = json.loads(baseline[0].payload)["accepted_tree_sha"]
    assert json.loads(receipts[0].payload)["accepted_tree_sha"] == accepted_tree
    assert get_head_tree(repo) == accepted_tree


@pytest.mark.asyncio
async def test_blocked_start_obligation_retries_to_graph_completion(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "blocked-start-retry"
    _init_repo(repo)
    run_id = "blocked-start-retry"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    preparation_attempts = 0

    async def prepare(_run_id: str, _payload: dict[str, object] | None) -> bool:
        nonlocal preparation_attempts
        preparation_attempts += 1
        return preparation_attempts > 1

    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=driver.run,
        workflow_preparer=prepare,
    )
    async with sessions() as session:
        await WorkflowService(session).start_run(run_id)
    await consumer._process_run(run_id)
    async with sessions() as session:
        blocked = await read_graph_lifecycle_view(session, run_id)
    assert blocked.status == "blocked"
    assert blocked.pending_activation is True
    assert "preparation did not complete" in (blocked.last_error or "")
    assert blocked.available_actions == ()

    await consumer._retry_blocked_graph_obligations_once()
    owned_task = consumer._graph_driver_tasks.get(run_id)
    assert owned_task is not None
    await asyncio.wait_for(owned_task, timeout=30)
    async with sessions() as session:
        completed = await read_graph_lifecycle_view(session, run_id)
        row = await WorkflowService(session).get_run(run_id)
    assert completed.status == "completed"
    assert completed.pending_activation is False
    assert row.status == RunStatus.DRAFT
    assert preparation_attempts == 2


@pytest.mark.asyncio
async def test_restart_applies_pending_pause_without_rearming_stale_active_row(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "restart-pending-pause"
    _init_repo(repo)
    run_id = "restart-pending-pause"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.status = RunStatus.ACTIVE.value
        await session.commit()
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id, reason="operator_pause")

    armed: list[str] = []

    async def graph_runner(received_run_id: str) -> None:
        armed.append(received_run_id)

    consumer = SignalConsumer(sessions, _create_service, graph_runner=graph_runner)
    assert await consumer.arm_graph_run(run_id) is False
    await consumer.start()
    try:
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            row = await WorkflowService(session).get_run(run_id)
        assert view.status == "paused"
        assert view.pending_stop is False
        assert row.status == RunStatus.ACTIVE
        assert armed == []
    finally:
        await consumer.stop()
