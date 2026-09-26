"""Graph lifecycle readback rejects stale compatibility-row authorization."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy import select, update

from orchestrator.api import create_app
from orchestrator.cli.main import cli
from orchestrator.config import AgentRunnerType, GlobalConfig, PathsConfig, RoutineConfig, RunStatus
from orchestrator.artifacts import ArtifactStore
from orchestrator.db import (
    EventV2Model,
    RunModel,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.git import WorktreeManager, get_head_tree
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    graph_aggregate_id,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.runners import AgentRunner
from orchestrator.workflow import (
    InvalidTransitionError,
    RunWorktreeCommitFailed,
    RunWorktreeCommitCompleted,
    SignalConsumer,
    GraphRunDriver,
    WorkflowService,
)
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    GradingAgent,
    SubmitAgent,
    _create_graph_run,
    _create_service,
    _driver,
    _init_repo,
    _routine,
    _seed_and_force_failed_graph,
    _shared_driver,
)
from tests.integration.test_graph_runner_e2e import (
    FixedClock,
    SequentialIds,
    _seed_active_run,
)
from tests.unit.graph_test_utils import canonical_event_payload
from orchestrator.api import cleanup_startup_worktrees_once
from orchestrator.state import create_run_from_routine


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


async def _assert_graph_resume_selection(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    initial_type: AgentRunnerType,
    request_type: str | None,
    request_config: dict[str, str],
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "resume-runner"
    _init_repo(repo)
    run_id = "resume-runner"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = initial_type.value
        row.runner_config = {"model": "old-model"}
        await session.commit()
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id, reason="manual_pause")
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    observed: list[tuple[AgentRunnerType | None, dict[str, object] | None]] = []

    async def observe_dispatch(_run_id: str) -> None:
        async with sessions() as session:
            run = await WorkflowService(session).get_run(run_id)
            observed.append((run.agent_runner_type, run.agent_runner_config))

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if initial_type == AgentRunnerType.RETIRED:
            before = await client.get(f"/api/runs/{run_id}")
            missing = await client.post(f"/api/runs/{run_id}/resume")
            assert "resume" in before.json()["available_actions"]
            assert missing.status_code == 409
            assert missing.json()["error"] == "retired_agent_runner"
        response = await client.post(
            f"/api/runs/{run_id}/resume",
            json={
                **({"agent_runner_type": request_type} if request_type is not None else {}),
                "agent_runner_config": request_config,
            },
        )
        assert response.status_code == 202, response.text
    consumer = SignalConsumer(sessions, _create_service, graph_runner=observe_dispatch)
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    if task is not None:
        await asyncio.wait_for(task, timeout=2)

    expected_type = AgentRunnerType(request_type) if request_type else initial_type
    assert observed == [(expected_type, request_config)]
    await consumer._process_run(run_id)
    async with sessions() as session:
        persisted = await WorkflowService(session).get_run(run_id)
        changed_events = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "agent_changed",
                )
            )
        ).all()
    assert persisted.agent_runner_config == request_config
    assert len(changed_events) == 1
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        readback = await client.get(f"/api/runs/{run_id}")
    assert readback.json()["agent_runner_type"] == expected_type.value
    assert readback.json()["agent_runner_config"] == request_config
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_resume_applies_requested_runner_before_driver_dispatch(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    await _assert_graph_resume_selection(
        graph_file_db,
        tmp_path,
        AgentRunnerType.CODEX_SERVER,
        "cli_subprocess",
        {"command": "claude", "model": "new-model"},
    )


@pytest.mark.asyncio
async def test_graph_resume_config_only_change_reaches_dispatch(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    await _assert_graph_resume_selection(
        graph_file_db,
        tmp_path,
        AgentRunnerType.CODEX_SERVER,
        None,
        {"model": "config-only-model"},
    )


@pytest.mark.asyncio
async def test_graph_resume_explicitly_replaces_retired_runner(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    await _assert_graph_resume_selection(
        graph_file_db,
        tmp_path,
        AgentRunnerType.RETIRED,
        "cli_subprocess",
        {"command": "claude", "model": "replacement"},
    )


@pytest.mark.asyncio
async def test_graph_resume_runner_selection_replays_after_consumer_restart(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "resume-consumer-restart"
    _init_repo(repo)
    run_id = "resume-consumer-restart"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    requested_config = {"command": "claude", "model": "fresh-model"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        accepted = await client.post(
            f"/api/runs/{run_id}/resume",
            json={
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": requested_config,
            },
        )
    assert accepted.status_code == 202, accepted.text

    # The first consumer commits the runner change and graph resume, then
    # cannot arm a driver. A new consumer must replay the accepted obligation.
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    async with sessions() as session:
        blocked = await read_graph_lifecycle_view(session, run_id)
        persisted = await WorkflowService(session).get_run(run_id)
    assert blocked.status == "blocked"
    assert persisted.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert persisted.agent_runner_config == requested_config

    observed: list[tuple[AgentRunnerType | None, dict[str, object] | None]] = []

    async def observe_dispatch(_run_id: str) -> None:
        async with sessions() as session:
            run = await WorkflowService(session).get_run(run_id)
            observed.append((run.agent_runner_type, run.agent_runner_config))

    restarted = SignalConsumer(sessions, _create_service, graph_runner=observe_dispatch)
    await restarted._retry_blocked_graph_obligations_once()
    task = restarted._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=2)
    await restarted._process_run(run_id)
    assert observed == [(AgentRunnerType.CLI_SUBPROCESS, requested_config)]
    async with sessions() as session:
        active = await read_graph_lifecycle_view(session, run_id)
        changes = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "agent_changed",
                )
            )
        ).all()
    assert active.status == "active"
    assert len(changes) == 1
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        readback = await client.get(f"/api/runs/{run_id}")
    assert readback.json()["agent_runner_type"] == "cli_subprocess"
    assert readback.json()["agent_runner_config"] == requested_config
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_resume_requested_model_reaches_scripted_runner_dispatch(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "resume-real-dispatch"
    _init_repo(repo)
    run_id = "resume-real-dispatch"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/runs/{run_id}/resume",
            json={
                "agent_runner_type": "cli_subprocess",
                "agent_runner_config": {"command": "claude", "model": "new-model"},
            },
        )
        assert response.status_code == 202, response.text

    selected: list[tuple[AgentRunnerType, dict[str, object] | None, str]] = []
    dispatch_order: list[str] = []
    agents = {"worker": SubmitAgent(), "verifier": GradingAgent("A")}
    clock, ids = FixedClock(), SequentialIds()

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: FixedClock,
        id_gen_arg: SequentialIds,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, object] | None = None,
        artifact_store: ArtifactStore,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        controller = GraphController(
            session_factory_arg, clock_arg, id_gen_arg, auto_dispatch=False
        )

        class ObservingAgentFactory(AgentFactory):
            def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
                selected.append((runner_type, runner_config, context.node_kind))
                return super().create_runner(context)

        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            ObservingAgentFactory(agents, dispatch_order),
            worktree_path=repo,
            artifact_store=artifact_store,
        )
        return controller, executor

    driver = GraphRunDriver(
        sessions,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
    )
    outcomes: list[object] = []

    async def run_driver(_run_id: str) -> None:
        outcomes.append(await driver.run(_run_id))

    consumer = SignalConsumer(sessions, _create_service, graph_runner=run_driver)
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=30)
    async with sessions() as session:
        after_dispatch = await read_graph_lifecycle_view(session, run_id)
    assert "worker" in dispatch_order, (after_dispatch, outcomes)
    assert selected
    assert all(
        runner_type == AgentRunnerType.CLI_SUBPROCESS
        and config == {"command": "claude", "model": "new-model"}
        for runner_type, config, _ in selected
    )
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_resume_rejects_worktree_reset_at_rest_boundary(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "resume-reset-rejected"
    _init_repo(repo)
    run_id = "resume-reset-rejected"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/runs/{run_id}/resume",
            json={"resume_strategy": "reset_worktree"},
        )
        readback = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 422
    assert "only the continue strategy" in response.json()["detail"]
    assert readback.json()["status"] == "paused"
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_start_worktree_preparation_failure_does_not_change_legacy_status(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "start-preparation-failure"
    _init_repo(repo)
    run_id = "start-preparation-failure"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)

    async def failed_preparation(_run_id: str, _payload: dict[str, object] | None) -> bool:
        async with sessions() as session:
            await WorkflowService(session).fail_worktree_creation(
                run_id, "repository checkout unavailable"
            )
        return False

    async with sessions() as session:
        await WorkflowService(session).start_run(run_id)
    consumer = SignalConsumer(sessions, _create_service, workflow_preparer=failed_preparation)
    await consumer._process_run(run_id)
    async with sessions() as session:
        row = await WorkflowService(session).get_run(run_id)
        view = await read_graph_lifecycle_view(session, run_id)
    assert row.status == RunStatus.DRAFT
    assert view.status == "blocked"
    assert "preparation did not complete" in (view.last_error or "")


@pytest.mark.asyncio
async def test_graph_resume_preparation_blocks_before_runner_change_then_retries(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "resume-preparation-retry"
    _init_repo(repo)
    run_id = "resume-preparation-retry"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    attempts = 0

    async def prepare(_run_id: str, _payload: dict[str, object] | None) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts > 1

    observed: list[AgentRunnerType | None] = []

    async def observe(_run_id: str) -> None:
        async with sessions() as session:
            observed.append((await WorkflowService(session).get_run(run_id)).agent_runner_type)

    async with sessions() as session:
        await WorkflowService(session).resume_run(
            run_id,
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            agent_runner_config={"command": "claude"},
            operator_request_id="resume-after-preparation",
        )
    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=observe,
    )
    await consumer._process_run(run_id)
    async with sessions() as session:
        before_retry = await WorkflowService(session).get_run(run_id)
        blocked = await read_graph_lifecycle_view(session, run_id)
    assert before_retry.agent_runner_type == AgentRunnerType.CODEX_SERVER
    assert blocked.status == "blocked"
    await consumer._retry_blocked_graph_obligations_once()
    task = consumer._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=2)
    assert attempts == 2
    assert observed == [AgentRunnerType.CLI_SUBPROCESS]


@pytest.mark.asyncio
async def test_graph_resume_continue_recovers_missing_git_checkout_before_dispatch(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repos = tmp_path / "repos"
    repos.mkdir()
    repo = repos / "resume-checkout"
    _init_repo(repo)
    worktrees = tmp_path / "worktrees"
    manager = WorktreeManager(repo, worktrees)
    checkout = manager.create("resume-checkout")
    run_id = "resume-checkout"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.worktree_path = str(checkout.path)
        await session.commit()
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    await asyncio.to_thread(manager.delete_path, checkout.path, force=True)
    assert not checkout.path.exists()

    config = GlobalConfig(paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(worktrees)))
    app = create_app(
        db_path=str(tmp_path / "graph-lifecycle-product.db"),
        global_config=config,
        spawn_agents=False,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/runs/{run_id}/resume",
            json={"resume_strategy": "continue"},
        )
        assert response.status_code == 202, response.text

    observed: list[Path] = []

    async def observe(_run_id: str) -> None:
        async with sessions() as session:
            run = await WorkflowService(session).get_run(run_id)
            assert run.worktree_path is not None
            observed.append(Path(run.worktree_path))

    async def prepare(_run_id: str, _payload: dict[str, object] | None) -> bool:
        return await app.state.runner_executor.prepare_worktree(run_id)

    consumer = SignalConsumer(
        sessions,
        _create_service,
        workflow_preparer=prepare,
        graph_runner=observe,
    )
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=2)
    assert len(observed) == 1
    assert observed[0].is_dir()
    assert observed[0].joinpath(".git").exists()
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_pause_diagnostics_survive_fresh_session_and_clear_on_resume(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "pause-diagnostics"
    _init_repo(repo)
    run_id = "pause-diagnostics"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/runs/{run_id}/pause",
            json={
                "reason": "graph_driver_crashed",
                "error_detail": "runner transport disconnected",
            },
        )
        assert response.status_code == 202, response.text
    pause_consumer = SignalConsumer(sessions, _create_service)
    original_delivery = await pause_consumer._fetch_next_event_signal(run_id)
    assert original_delivery is not None
    await pause_consumer._process_run(run_id)
    async with sessions() as session:
        paused = await read_graph_lifecycle_view(session, run_id)
    assert paused.status == "paused"
    assert paused.pause_reason == "graph_driver_crashed"
    assert paused.last_error == "runner transport disconnected"
    async with sessions() as session:
        first_pause_events = list(
            await session.scalars(
                select(EventV2Model.position).where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "run_lifecycle_changed",
                )
            )
        )
    assert await pause_consumer._dispatch_event_signal(run_id, original_delivery)
    async with sessions() as session:
        repeated_pause_events = list(
            await session.scalars(
                select(EventV2Model.position).where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "run_lifecycle_changed",
                )
            )
        )
        repeated = await read_graph_lifecycle_view(session, run_id)
    assert repeated_pause_events == first_pause_events
    assert repeated.pause_reason == "graph_driver_crashed"
    assert repeated.last_error == "runner transport disconnected"
    await app.state.engine.dispose()
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        readback = await client.get(f"/api/runs/{run_id}")
    assert readback.json()["pause_reason"] == "graph_driver_crashed"
    assert readback.json()["last_error"] == "runner transport disconnected"
    cli_result = await asyncio.to_thread(
        CliRunner().invoke,
        cli,
        ["runs", "status", run_id, "--url", "http://test"],
        obj={"status_transport": ASGITransport(app=app)},
    )
    assert cli_result.exit_code == 0, cli_result.output
    cli_output = cli_result.output
    assert "Status: paused" in cli_output
    assert "Pause reason: graph_driver_crashed" in cli_output
    assert "Error detail: runner transport disconnected" in cli_output

    async with sessions() as session:
        await WorkflowService(session).resume_run(run_id, operator_request_id="resume-diagnostics")

    async def held_graph_runner(_run_id: str) -> None:
        return None

    consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    if task is not None:
        await asyncio.wait_for(task, timeout=2)
    async with sessions() as session:
        resumed = await read_graph_lifecycle_view(session, run_id)
    assert resumed.status == "active"
    assert resumed.pause_reason is None
    assert resumed.last_error is None

    controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
    await controller.handle_command(run_id, await controller.current_position(run_id), "resume")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        second_pause = await client.post(
            f"/api/runs/{run_id}/pause",
            json={"reason": "agent_execution_error", "error_detail": "subprocess exited 9"},
        )
    assert second_pause.status_code == 202, second_pause.text
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    async with sessions() as session:
        second_failure = await read_graph_lifecycle_view(session, run_id)
    assert second_failure.status == "paused"
    assert second_failure.pause_reason == "agent_execution_error"
    assert second_failure.last_error == "subprocess exited 9"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        second_readback = await client.get(f"/api/runs/{run_id}")
    assert second_readback.status_code == 200
    assert second_readback.json()["pause_reason"] == "agent_execution_error"
    assert second_readback.json()["last_error"] == "subprocess exited 9"

    async with sessions() as session:
        await WorkflowService(session).resume_run(run_id, operator_request_id="resume-again")
    second_consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
    await second_consumer._process_run(run_id)
    second_task = second_consumer._graph_driver_tasks.get(run_id)
    if second_task is not None:
        await asyncio.wait_for(second_task, timeout=2)
    await controller.handle_command(run_id, await controller.current_position(run_id), "resume")
    async with sessions() as session:
        await WorkflowService(session).pause_run(run_id, reason="manual_pause")
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    async with sessions() as session:
        manual = await read_graph_lifecycle_view(session, run_id)
    assert manual.status == "paused"
    assert manual.pause_reason == "manual_pause"
    assert manual.last_error is None
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_graph_failure_replaces_prior_pause_diagnostics_in_api_readback(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "failure-replaces-pause"
    _init_repo(repo)
    run_id = "failure-replaces-pause"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pause = await client.post(
            f"/api/runs/{run_id}/pause",
            json={
                "reason": "graph_driver_crashed",
                "error_detail": "runner transport disconnected",
            },
        )
        assert pause.status_code == 202, pause.text
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    controller = GraphController(sessions, FixedClock(), SequentialIds(), auto_dispatch=False)
    position = await controller.current_position(run_id)
    resuming = await controller.handle_command(run_id, position, "resume")
    await controller.handle_command(run_id, resuming.projection_position, "resume")
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "fail",
        {"reason": "dispatch failed after resume"},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        readback = await client.get(f"/api/runs/{run_id}")
    assert readback.status_code == 200
    assert readback.json()["status"] == "failed"
    assert readback.json()["pause_reason"] is None
    assert readback.json()["last_error"] == "dispatch failed after resume"
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_startup_retention_preserves_reopened_graph_worktree_with_old_failed_row(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repos = tmp_path / "repos"
    worktrees = tmp_path / "worktrees"
    repo = repos / "retention"
    repos.mkdir()
    _init_repo(repo)
    run_id = "retention-reopen"
    checkout = WorktreeManager(repo, worktrees).create(run_id)
    artifact = checkout.path / "keep-me.txt"
    artifact.write_text("Active graph work\n")
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=checkout.path)
    await _seed_and_force_failed_graph(
        sessions, routine, run_id=run_id, clock=FixedClock(), ids=SequentialIds()
    )
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.status = RunStatus.FAILED.value
        row.completed_at = datetime.now(timezone.utc) - timedelta(days=60)
        await session.commit()
        await WorkflowService(session).resume_run(
            run_id, operator_request_id="operator-reopens-failed-graph"
        )

    async def held_graph_runner(_run_id: str) -> None:
        return None

    consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    if task is not None:
        await asyncio.wait_for(task, timeout=2)
    async with sessions() as session:
        assert (await read_graph_lifecycle_view(session, run_id)).status == "active"
    config = GlobalConfig(
        paths=PathsConfig(
            repos_dir=str(repos), worktrees_dir=str(worktrees), worktree_retention_days=30
        )
    )
    app = create_app(
        db_path=str(tmp_path / "graph-lifecycle-product.db"),
        global_config=config,
        spawn_agents=False,
    )
    async with app.router.lifespan_context(app):
        assert artifact.read_text() == "Active graph work\n"
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_startup_retention_rechecks_after_reopen_during_cleanup(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repos = tmp_path / "repos"
    repos.mkdir()
    repo = repos / "retention-race"
    _init_repo(repo)
    worktrees = tmp_path / "worktrees"
    run_id = "retention-race"
    checkout = WorktreeManager(repo, worktrees).create(run_id)
    artifact = checkout.path / "keep-me.txt"
    artifact.write_text("Reopened before deletion\n")
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=checkout.path)
    await _seed_and_force_failed_graph(
        sessions, routine, run_id=run_id, clock=FixedClock(), ids=SequentialIds()
    )
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.status = RunStatus.FAILED.value
        row.completed_at = datetime.now(timezone.utc) - timedelta(days=60)
        await session.commit()

    async def reopen_before_recheck(_run_id: str) -> None:
        async with sessions() as session:
            await WorkflowService(session).resume_run(
                run_id, operator_request_id="reopen-while-cleanup-is-listing"
            )

        async def held_graph_runner(_driver_run_id: str) -> None:
            return None

        consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
        await consumer._process_run(run_id)
        task = consumer._graph_driver_tasks.get(run_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=2)

    app = FastAPI()
    app.state.session_factory = sessions
    app.state.global_config = GlobalConfig(
        paths=PathsConfig(
            repos_dir=str(repos), worktrees_dir=str(worktrees), worktree_retention_days=30
        )
    )
    assert (
        await cleanup_startup_worktrees_once(app, before_expiry_recheck=reopen_before_recheck) == 0
    )
    assert artifact.read_text() == "Reopened before deletion\n"


@pytest.mark.asyncio
async def test_startup_retention_keeps_paused_stopping_finalizing_and_failed_graphs(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repos = tmp_path / "repos"
    repos.mkdir()
    repo = repos / "retention-states"
    _init_repo(repo)
    worktrees = tmp_path / "worktrees"
    manager = WorktreeManager(repo, worktrees)
    expected_status = {
        "paused": "paused",
        "pausing": "stopping",
        "finalizing": "finalizing",
        "finalization-failed": "finalization_failed",
        "failed": "failed",
    }
    paths: list[Path] = []
    old = datetime.now(timezone.utc) - timedelta(days=60)
    for index, (name, status) in enumerate(expected_status.items()):
        checkout = manager.create(name)
        paths.append(checkout.path)
        (checkout.path / "keep.txt").write_text(name)
        await _create_graph_run(sessions, _routine(), run_id=name, repo=checkout.path)
        graph_state = "completed" if name.startswith("finaliz") else name
        async with sessions() as session:
            await GraphEventStore(session).append_events(
                name,
                0,
                [
                    EventEnvelope(
                        event_id=f"retention-state-{index}",
                        run_id=name,
                        position=-1,
                        event_type="run_lifecycle_changed",
                        schema_version=1,
                        actor=Actor(kind=ActorKind.CONTROLLER),
                        timestamp=FakeClock().now(),
                        payload=canonical_event_payload(
                            "run_lifecycle_changed", {"to_state": graph_state}
                        ),
                    )
                ],
            )
            if name == "finalization-failed":
                await create_wired_event_store_v2(session).append(
                    RunWorktreeCommitFailed(
                        run_id=name,
                        task_id="__run_finalization__",
                        worktree_path=str(checkout.path),
                        commit_type="graph_run_finalization",
                        message="Failed graph finalization",
                        error="Git commit failed",
                    )
                )
            row = await session.get(RunModel, name)
            assert row is not None
            row.status = RunStatus.FAILED.value
            row.completed_at = old
            await commit_with_event_outbox(session)
        async with sessions() as session:
            assert (await read_graph_lifecycle_view(session, name)).status == status

    app = FastAPI()
    app.state.session_factory = sessions
    app.state.global_config = GlobalConfig(
        paths=PathsConfig(
            repos_dir=str(repos), worktrees_dir=str(worktrees), worktree_retention_days=30
        )
    )
    assert await cleanup_startup_worktrees_once(app) == 0
    assert all(path.joinpath("keep.txt").exists() for path in paths)


@pytest.mark.asyncio
async def test_startup_retention_expires_finalized_graph_with_draft_row_and_legacy_terminal(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repos = tmp_path / "repos"
    worktrees = tmp_path / "worktrees"
    repos.mkdir()
    repo = repos / "retention"
    _init_repo(repo)
    manager = WorktreeManager(repo, worktrees)
    graph_checkout = manager.create("completed-graph")
    legacy_checkout = manager.create("completed-legacy")
    empty_routine = RoutineConfig.model_validate(
        {"id": "retention-empty", "name": "Retention empty", "steps": []}
    )
    await _create_graph_run(
        sessions, empty_routine, run_id="completed-graph", repo=graph_checkout.path
    )
    result = await _driver(sessions, repo=graph_checkout.path, agents={}, dispatch_order=[]).run(
        "completed-graph"
    )
    assert result.completed is True

    async with sessions() as session:
        legacy = create_run_from_routine(_routine(), repo_name=repo.name, source_branch="main")
        legacy.id = "completed-legacy"
        legacy.execution_mode = "legacy"
        legacy.worktree_path = str(legacy_checkout.path)
        await WorkflowService(session).create_run(legacy)
        old = datetime.now(timezone.utc) - timedelta(days=60)
        await session.execute(
            update(EventV2Model)
            .where(
                EventV2Model.aggregate_id == "completed-graph",
                EventV2Model.event_type == "run_worktree_commit_completed",
            )
            .values(timestamp=old.isoformat())
        )
        row = await session.get(RunModel, "completed-legacy")
        assert row is not None
        row.status = RunStatus.COMPLETED.value
        row.completed_at = old
        await session.commit()
        graph_row = await session.get(RunModel, "completed-graph")
        assert graph_row is not None
        assert graph_row.status == RunStatus.DRAFT.value

    config = GlobalConfig(
        paths=PathsConfig(
            repos_dir=str(repos), worktrees_dir=str(worktrees), worktree_retention_days=30
        )
    )
    app = create_app(
        db_path=str(tmp_path / "graph-lifecycle-product.db"),
        global_config=config,
        spawn_agents=False,
    )
    async with app.router.lifespan_context(app):
        assert not graph_checkout.path.exists()
        assert not legacy_checkout.path.exists()
    await app.state.engine.dispose()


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
