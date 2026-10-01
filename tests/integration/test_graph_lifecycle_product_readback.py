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

from orchestrator.api import ResumeRunRequest, create_app
from orchestrator.cli.main import cli
from orchestrator.config import AgentRunnerType, GlobalConfig, PathsConfig, RoutineConfig, RunStatus
from orchestrator.artifacts import ArtifactStore
from orchestrator.db import (
    EventV2Model,
    GraphProjectionSnapshotModel,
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
    GraphRunLifecycleService,
    graph_aggregate_id,
    read_graph_continuation_facts,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.runners import AgentRunner
from orchestrator.workflow import (
    InvalidTransitionError,
    PersistentEventEmitter,
    RunWorktreeCommitFailed,
    RunWorktreeCommitCompleted,
    SignalConsumer,
    EventSignalTransport,
    GraphRunDriver,
    SignalQueue,
    WorkflowService,
    WorkflowSignal,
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


RESUME_PAYLOAD = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "transition_resume_payload.json").read_text(
        encoding="utf-8"
    )
)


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
        await GraphRunLifecycleService(session).start_run(run_id)
    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        row = await WorkflowService(session).get_run(run_id)
    assert view.status == "draft"
    assert view.pending_activation is True
    assert view.available_actions == ()
    assert row.status == RunStatus.DRAFT
    async with sessions() as session:
        with pytest.raises(InvalidTransitionError):
            await GraphRunLifecycleService(session).start_run(run_id)


@pytest.mark.asyncio
async def test_graph_lifecycle_uses_graph_history_with_stale_mode_row(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "graph-lifecycle-boundary"
    _init_repo(repo)
    run_id = "graph-lifecycle-boundary"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)

    async with sessions() as session:
        await session.execute(
            update(RunModel).where(RunModel.id == run_id).values(execution_mode="legacy")
        )
        await session.commit()

    async with sessions() as session:
        await GraphRunLifecycleService(session).pause_run(run_id, reason="manual_pause")
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    async with sessions() as session:
        assert (await read_graph_lifecycle_view(session, run_id)).status == "paused"
        await GraphRunLifecycleService(session).cancel_run(run_id)
    await SignalConsumer(sessions, _create_service)._process_run(run_id)
    async with sessions() as session:
        assert (await read_graph_lifecycle_view(session, run_id)).status == "cancelled"
        signals = list(
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_enqueued",
                )
            )
        )
    assert len(signals) == 2


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_pause_quiesces_orphaned_graph_without_root_when_no_effects_remain(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "orphaned-root"
    _init_repo(repo)
    run_id = "orphaned-root"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        await session.execute(
            update(RunModel)
            .where(RunModel.id == run_id)
            .values(worktree_path=str(tmp_path / "missing-worktree"))
        )
        await session.commit()
        await GraphRunLifecycleService(session).pause_run(run_id, reason="operator_pause")

    driver = _driver(sessions, repo=repo, agents={}, dispatch_order=[])
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_safe_effect_drainer=driver.quiesce_run,
    )
    await consumer._process_run(run_id)

    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
    assert view.status == "paused"
    assert view.last_error is None


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_orphaned_graph_with_active_lease_remains_stopping(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "leased-orphan"
    _init_repo(repo)
    run_id = "leased-orphan"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    controller = await _seed_active_run(
        sessions, run_id, FixedClock(), SequentialIds(), routine=routine
    )
    await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    async with sessions() as session:
        await session.execute(
            update(RunModel)
            .where(RunModel.id == run_id)
            .values(worktree_path=str(tmp_path / "missing-worktree"))
        )
        await session.commit()
        await GraphRunLifecycleService(session).pause_run(run_id, reason="operator_pause")

    driver = _driver(sessions, repo=repo, agents={}, dispatch_order=[])
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_safe_effect_drainer=driver.quiesce_run,
    )
    await consumer._process_run(run_id)

    async with sessions() as session:
        view = await read_graph_lifecycle_view(session, run_id)
    assert view.status == "stopping"
    assert "worktree path" in (view.last_error or "")


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_run_list_retains_other_graphs_when_one_summary_revision_is_stale(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    routine = _routine()
    for run_id in ("stale-summary", "current-summary"):
        repo = tmp_path / run_id
        _init_repo(repo)
        await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
        await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        snapshot = await session.get(GraphProjectionSnapshotModel, "stale-summary")
        assert snapshot is not None
        snapshot.decisions = {}
        await session.commit()

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/runs?status=active&limit=10")
        detail = await client.get("/api/runs/stale-summary")
    await app.state.engine.dispose()

    assert response.status_code == 200, response.text
    listed = {run["id"]: run for run in response.json()["runs"]}
    assert set(listed) == {"stale-summary", "current-summary"}
    assert listed["stale-summary"]["graph_step_summary_available"] is False
    assert listed["stale-summary"]["steps"] == []
    assert listed["current-summary"]["graph_step_summary_available"] is True
    assert listed["current-summary"]["steps"]
    assert detail.status_code == 200, detail.text
    assert detail.json()["graph_step_summary_available"] is False
    assert detail.json()["steps"] == []
    assert detail.json()["routine_embedded"] is not None


@pytest.mark.asyncio
async def test_graph_runner_selection_emits_once_through_graph_lifecycle_service(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "graph-runner-selection-boundary"
    _init_repo(repo)
    run_id = "graph-runner-selection-boundary"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)

    async with sessions() as session:
        emitter = PersistentEventEmitter(create_wired_event_store_v2(session))
        notified: list[str] = []
        emitter.add_listener(lambda event: notified.append(event.event_type))
        graph_service = GraphRunLifecycleService(session, event_emitter=emitter)
        selected = await graph_service.apply_graph_runner_selection(
            run_id,
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            agent_runner_config={"command": "codex"},
        )
        repeated = await graph_service.apply_graph_runner_selection(
            run_id,
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            agent_runner_config={"command": "codex"},
        )
        events = list(
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "agent_changed",
                )
            )
        )

    assert selected.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert selected.agent_runner_config == {"command": "codex"}
    assert repeated.agent_runner_config == selected.agent_runner_config
    assert len(events) == 1
    assert notified == ["agent_changed"]


@pytest.mark.asyncio
async def test_retired_worktree_evidence_route_is_absent_while_graph_digest_remains(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "graph-evidence-route-boundary"
    _init_repo(repo)
    run_id = "graph-evidence-route-boundary"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        retired = await client.get(f"/api/runs/{run_id}/evidence")
        digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
    await app.state.engine.dispose()

    assert retired.status_code == 404
    assert digest.status_code == 200, digest.text


@pytest.mark.asyncio
async def test_graph_lifecycle_service_preserves_accepted_start_readback(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "graph-lifecycle-service"
    _init_repo(repo)
    run_id = "graph-lifecycle-service"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)

    async with sessions() as session:
        graph_service = GraphRunLifecycleService(session)
        accepted = await graph_service.start_run(run_id)
        view = await graph_service.lifecycle_view(run_id)
        assert accepted.status == RunStatus.DRAFT
        assert view.status == "draft"
        assert view.pending_activation is True
        assert view.available_actions == ()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_graph_run_api_steps_follow_graph_completion_without_legacy_rows(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "graph-derived-steps"
    _init_repo(repo)
    run_id = "graph-derived-steps"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await session.execute(
            update(RunModel).where(RunModel.id == run_id).values(execution_mode="legacy")
        )
        await session.commit()
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )

    outcome = await driver.run(run_id)
    assert outcome.completed is True
    async with sessions() as session:
        row = await GraphRunLifecycleService(session).get_run(run_id)
        assert row.steps == []

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await client.get(f"/api/runs/{run_id}")
        listing = await client.get("/api/runs?limit=1000")
        digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
        rejected_pause = await client.post(f"/api/runs/{run_id}/pause")
        rejected_cancel = await client.post(f"/api/runs/{run_id}/cancel")
    assert detail.status_code == 200, detail.text
    payload = detail.json()
    assert payload["status"] == "completed"
    assert payload["execution_mode"] == "graph"
    assert payload["steps"][0]["completed"] is True
    assert payload["steps"][0]["tasks"][0]["status"] == "completed"
    assert listing.status_code == 200, listing.text
    listed = next(item for item in listing.json()["runs"] if item["id"] == run_id)
    assert listed["status"] == "completed"
    assert listed["steps"][0]["tasks"][0]["status"] == "completed"
    assert digest.status_code == 200, digest.text
    assert digest.json()["execution_mode"] == "graph"
    assert rejected_pause.status_code == 409
    assert rejected_cancel.status_code == 409
    await app.state.engine.dispose()


async def _assert_graph_resume_selection(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    initial_type: AgentRunnerType,
    request_type: str | None,
    request_config: dict[str, str],
    *,
    exact_payload: dict[str, object] | None = None,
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
        await GraphRunLifecycleService(session).pause_run(run_id, reason="manual_pause")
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
            assert before.json()["action_availability"]["resume"] == {
                "available": True,
                "required_inputs": ["agent_runner"],
            }
            assert missing.status_code == 409
            assert missing.json()["error"] == "retired_agent_runner"
        request_payload = exact_payload or {
            **({"agent_runner_type": request_type} if request_type is not None else {}),
            "agent_runner_config": request_config,
            "resume_strategy": "continue",
        }
        response = await client.post(f"/api/runs/{run_id}/resume", json=request_payload)
        assert response.status_code == 202, response.text
        if exact_payload is not None:
            pending = (await client.get(f"/api/runs/{run_id}")).json()
            assert pending["status"] == "paused"
            assert "resume" not in pending["available_actions"]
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
    assert readback.json()["status"] == "active"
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
    assert ResumeRunRequest.model_validate(RESUME_PAYLOAD).model_dump(
        exclude_none=True, mode="json"
    ) == {**RESUME_PAYLOAD, "confirm_skip_clarifications": False}
    await _assert_graph_resume_selection(
        graph_file_db,
        tmp_path,
        AgentRunnerType.RETIRED,
        RESUME_PAYLOAD["agent_runner_type"],
        RESUME_PAYLOAD["agent_runner_config"],
        exact_payload=RESUME_PAYLOAD,
    )


@pytest.mark.asyncio
async def test_graph_resume_duplicate_pending_rest_request_is_a_stable_noop(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """One pending REST intent creates one obligation, edge, and driver arm."""
    _, sessions = graph_file_db
    repo = tmp_path / "duplicate-pending-resume"
    _init_repo(repo)
    run_id = "duplicate-pending-resume"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    await _seed_active_run(sessions, run_id, FixedClock(), SequentialIds(), routine=routine)
    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = AgentRunnerType.RETIRED.value
        row.runner_config = {"legacy": "unchanged-until-delivery"}
        await session.commit()
        await GraphRunLifecycleService(session).pause_run(run_id, reason="manual_pause")
    await SignalConsumer(sessions, _create_service)._process_run(run_id)

    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(f"/api/runs/{run_id}/resume", json=RESUME_PAYLOAD)
        pending = (await client.get(f"/api/runs/{run_id}")).json()
        second = await client.post(f"/api/runs/{run_id}/resume", json=RESUME_PAYLOAD)
    assert first.status_code == 202
    assert pending["status"] == "paused"
    assert pending["action_availability"].get("resume", {"available": False})["available"] is False
    assert second.status_code == 409

    async with sessions() as session:
        persisted_pending = await WorkflowService(session).get_run(run_id)
        durable_pending = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        graph_pending = await GraphEventStore(session).read_run(run_id)
    resume_signals = [
        event
        for event in durable_pending
        if event.event_type == "signal_enqueued"
        and json.loads(event.payload).get("signal_type") == "resume"
    ]
    assert len(resume_signals) == 1
    resume_signal = resume_signals[0]
    enqueued_position = resume_signal.position
    serialized_signal = json.loads(resume_signal.payload)
    signal_timestamp = serialized_signal.pop("timestamp")
    queued_payload = serialized_signal["payload"]
    operator_request_id = queued_payload["operator_request_id"]
    assert isinstance(operator_request_id, str) and operator_request_id
    assert serialized_signal == {
        "run_id": run_id,
        "event_type": "signal_enqueued",
        "signal_type": "resume",
        "payload": {
            **RESUME_PAYLOAD,
            "operator_request_id": operator_request_id,
        },
    }
    assert resume_signal.aggregate_id == run_id
    assert resume_signal.event_type == "signal_enqueued"
    assert resume_signal.position == enqueued_position
    assert enqueued_position > 0
    assert resume_signal.version > 0
    assert resume_signal.timestamp == signal_timestamp
    assert datetime.fromisoformat(signal_timestamp).tzinfo is not None
    queued_payload = serialized_signal["payload"]
    assert persisted_pending.agent_runner_type == AgentRunnerType.RETIRED
    assert persisted_pending.agent_runner_config == {"legacy": "unchanged-until-delivery"}
    assert (
        sum(
            event.event_type == "graph_lifecycle_obligation_accepted"
            and json.loads(event.payload)["signal_type"] == "resume"
            for event in durable_pending
        )
        == 0
    )
    pending_edge_count = sum(event.event_type == "run_lifecycle_changed" for event in graph_pending)

    arms: list[str] = []

    async def observe_dispatch(received_run_id: str) -> None:
        arms.append(received_run_id)

    consumer = SignalConsumer(sessions, _create_service, graph_runner=observe_dispatch)
    await consumer._process_run(run_id)
    task = consumer._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=2)
    await consumer._process_run(run_id)

    async with sessions() as session:
        delivered = await WorkflowService(session).get_run(run_id)
        durable_delivered = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        graph_delivered = await GraphEventStore(session).read_run(run_id)
    delivered_counts = (
        sum(
            event.event_type == "graph_lifecycle_obligation_accepted"
            and json.loads(event.payload)["signal_type"] == "resume"
            for event in durable_delivered
        ),
        sum(event.event_type == "run_lifecycle_changed" for event in graph_delivered),
        len(arms),
    )
    assert delivered_counts == (1, pending_edge_count + 1, 1)
    assert delivered.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert delivered.agent_runner_config == RESUME_PAYLOAD["agent_runner_config"]
    accepted_obligations = [
        json.loads(event.payload)
        for event in durable_delivered
        if event.event_type == "graph_lifecycle_obligation_accepted"
        and json.loads(event.payload)["signal_type"] == "resume"
    ]
    assert accepted_obligations == [
        {
            "event_type": "graph_lifecycle_obligation_accepted",
            "run_id": run_id,
            "timestamp": accepted_obligations[0]["timestamp"],
            "obligation_id": f"signal:{enqueued_position}",
            "signal_type": "resume",
            "enqueued_position": enqueued_position,
            "payload": queued_payload,
        }
    ]
    resume_edges = [
        event
        for event in graph_delivered
        if event.event_type == "run_lifecycle_changed"
        and event.payload.get("continuation_request_id") == operator_request_id
    ]
    assert len(resume_edges) == 1
    assert resume_edges[0].payload == {
        "command_type": "resume",
        "from_state": "paused",
        "to_state": "resuming",
        "trigger": f"signal:{enqueued_position}",
        "continuation_request_id": operator_request_id,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        delivered_readback = (await client.get(f"/api/runs/{run_id}")).json()
    assert delivered_readback["status"] == "active"
    assert delivered_readback["agent_runner_type"] == RESUME_PAYLOAD["agent_runner_type"]
    assert delivered_readback["agent_runner_config"] == RESUME_PAYLOAD["agent_runner_config"]

    restarted = SignalConsumer(sessions, _create_service, graph_runner=observe_dispatch)
    await restarted._process_run(run_id)
    async with sessions() as session:
        durable_restarted = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        graph_restarted = await GraphEventStore(session).read_run(run_id)
    assert (
        sum(
            event.event_type == "signal_enqueued"
            and json.loads(event.payload).get("signal_type") == "resume"
            for event in durable_restarted
        ),
        sum(
            event.event_type == "graph_lifecycle_obligation_accepted"
            and json.loads(event.payload)["signal_type"] == "resume"
            for event in durable_restarted
        ),
        sum(event.event_type == "run_lifecycle_changed" for event in graph_restarted),
        len(arms),
    ) == (1, *delivered_counts)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        final = (await client.get(f"/api/runs/{run_id}")).json()
    assert final["status"] == "active"
    assert final["agent_runner_type"] == RESUME_PAYLOAD["agent_runner_type"]
    assert final["agent_runner_config"] == RESUME_PAYLOAD["agent_runner_config"]
    await app.state.engine.dispose()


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
        await GraphRunLifecycleService(session).pause_run(run_id)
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
        await GraphRunLifecycleService(session).pause_run(run_id)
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
        await GraphRunLifecycleService(session).pause_run(run_id)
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
async def test_graph_start_worktree_preparation_failure_preserves_compatibility_status(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "start-preparation-failure"
    _init_repo(repo)
    run_id = "start-preparation-failure"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await session.execute(
            update(RunModel).where(RunModel.id == run_id).values(execution_mode="legacy")
        )
        await session.commit()

    async def failed_preparation(_run_id: str, _payload: dict[str, object] | None) -> bool:
        async with sessions() as session:
            await WorkflowService(session).fail_worktree_creation(
                run_id, "repository checkout unavailable"
            )
        return False

    async with sessions() as session:
        await GraphRunLifecycleService(session).start_run(run_id)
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
        await GraphRunLifecycleService(session).pause_run(run_id)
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
        await GraphRunLifecycleService(session).resume_run(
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
        await GraphRunLifecycleService(session).pause_run(run_id)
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
        return await app.state.graph_worktree_preparer.prepare(run_id)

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
        await GraphRunLifecycleService(session).resume_run(
            run_id, operator_request_id="resume-diagnostics"
        )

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
        await GraphRunLifecycleService(session).resume_run(
            run_id, operator_request_id="resume-again"
        )
    second_consumer = SignalConsumer(sessions, _create_service, graph_runner=held_graph_runner)
    await second_consumer._process_run(run_id)
    second_task = second_consumer._graph_driver_tasks.get(run_id)
    if second_task is not None:
        await asyncio.wait_for(second_task, timeout=2)
    await controller.handle_command(run_id, await controller.current_position(run_id), "resume")
    async with sessions() as session:
        await GraphRunLifecycleService(session).pause_run(run_id, reason="manual_pause")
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
        await GraphRunLifecycleService(session).resume_run(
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
            await GraphRunLifecycleService(session).resume_run(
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
async def test_startup_retention_expires_finalized_graph_and_preserves_orphan_checkout(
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
    orphan_checkout = manager.create("removed-legacy-run")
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
        old = datetime.now(timezone.utc) - timedelta(days=60)
        await session.execute(
            update(EventV2Model)
            .where(
                EventV2Model.aggregate_id == "completed-graph",
                EventV2Model.event_type == "run_worktree_commit_completed",
            )
            .values(timestamp=old.isoformat())
        )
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
        assert orphan_checkout.path.exists()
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
        await GraphRunLifecycleService(session).start_run(run_id)
    await consumer._process_run(run_id)
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            assert view.run_state is None
            assert view.pending_activation is True
            assert view.available_actions == ()
            with pytest.raises(InvalidTransitionError):
                await GraphRunLifecycleService(session).start_run(run_id)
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
        await GraphRunLifecycleService(session).start_run(run_id)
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
            await GraphRunLifecycleService(session).pause_run(run_id)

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
    app = create_app(db_path=str(tmp_path / "graph-lifecycle-product.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/runs/{run_id}")
    await app.state.engine.dispose()
    assert view.status == "blocked"
    assert view.available_actions == ()
    assert "Canonical graph history is missing" in (view.last_error or "")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "blocked"
    assert "Canonical graph history is missing" in (response.json()["last_error"] or "")
    async with sessions() as session:
        with pytest.raises(InvalidTransitionError):
            await GraphRunLifecycleService(session).start_run(run_id)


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
        facts = await read_graph_continuation_facts(session, run_id)
    assert view.run_state == "completed"
    assert view.status == "blocked"
    assert view.finalization_receipt is False
    assert facts.finalization_receipt is False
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
        facts = await read_graph_continuation_facts(session, run_id)
        row = await WorkflowService(session).get_run(run_id)
        events = (
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        ).all()
    baseline = [e for e in events if e.event_type == "graph_finalization_baseline_accepted"]
    receipts = [e for e in events if e.event_type == "run_worktree_commit_completed"]
    assert view.status == "completed"
    assert facts.finalization_receipt is True
    assert row.status == RunStatus.DRAFT
    assert len(baseline) == 1
    assert len(receipts) == 1
    accepted_tree = json.loads(baseline[0].payload)["accepted_tree_sha"]
    assert json.loads(receipts[0].payload)["accepted_tree_sha"] == accepted_tree
    assert get_head_tree(repo) == accepted_tree


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_operator_resume_retries_only_missing_accepted_tree_finalization_receipt(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = graph_file_db
    repo = tmp_path / "retry-finalization"
    _init_repo(repo)
    run_id = "retry-finalization"
    routine = RoutineConfig.model_validate(
        {"id": "retry-finalization", "name": "Retry finalization", "steps": []}
    )
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    driver = _driver(sessions, repo=repo, agents={}, dispatch_order=[])
    assert (await driver.run(run_id)).completed is True

    async with sessions() as session:
        receipt = await session.scalar(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "run_worktree_commit_completed",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
        assert receipt is not None
        historical_payload = json.loads(receipt.payload)
        historical_payload["accepted_tree_sha"] = None
        receipt.payload = json.dumps(historical_payload)
        await session.commit()

    async with sessions() as session:
        before = await read_graph_continuation_facts(session, run_id)
        assert before.state == "completed"
        assert before.finalization_receipt is False
        await GraphRunLifecycleService(session).resume_run(
            run_id, operator_request_id="retry-finalization-receipt"
        )

    consumer = SignalConsumer(sessions, _create_service, graph_runner=driver.run)
    await consumer._process_run(run_id)
    assert consumer.graph_driver_ownership(run_id).owned is False

    async with sessions() as session:
        after = await read_graph_continuation_facts(session, run_id)
        view = await read_graph_lifecycle_view(session, run_id)
        graph_edges = list(
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "run_lifecycle_changed",
                )
            )
        )
        receipts = list(
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "run_worktree_commit_completed",
                )
            )
        )
    assert after.state == "completed"
    assert after.finalization_receipt is True
    assert view.status == "completed"
    assert (
        sum(
            json.loads(event.payload)["payload"].get("to_state") == "completed"
            for event in graph_edges
        )
        == 1
    )
    assert len(receipts) == 2
    assert json.loads(receipts[-1].payload)["accepted_tree_sha"] == get_head_tree(repo)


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
        await GraphRunLifecycleService(session).start_run(run_id)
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
        await GraphRunLifecycleService(session).pause_run(run_id, reason="operator_pause")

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


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_failed_graph_rejects_automatic_clarification_but_operator_resume_rearms_driver(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Both deliveries cross the real consumer/controller boundary; only the operator wins."""
    _, sessions = graph_file_db
    repo = tmp_path / "failed-clarification-vs-operator"
    _init_repo(repo)
    run_id = "failed-clarification-vs-operator"
    routine = _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await _seed_and_force_failed_graph(sessions, routine, run_id=run_id, clock=clock, ids=ids)
    async with sessions() as session:
        queue = SignalQueue(EventSignalTransport(create_wired_event_store_v2(session)))
        automatic_signal = await queue.enqueue(
            run_id,
            WorkflowSignal.RESUME,
            {
                "source": "clarification_response",
                "clarification_request_id": "answered-after-failure",
                "clarification_pause_position": 41,
                "clarification_pause_obligation_id": "signal:41",
                "expected_pause_reason": "awaiting_user_input",
            },
        )
        await commit_with_event_outbox(session)

    dispatches: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=dispatches,
        clock=clock,
        ids=ids,
    )
    started = asyncio.Event()
    release = asyncio.Event()
    outcomes: list[object] = []

    async def run_driver(received_run_id: str) -> None:
        started.set()
        await release.wait()
        outcomes.append(await driver.run(received_run_id))

    automatic = SignalConsumer(sessions, _create_service, graph_runner=run_driver)
    await automatic._process_run(run_id)
    assert automatic.graph_driver_ownership(run_id).owned is False
    async with sessions() as session:
        failed = await read_graph_lifecycle_view(session, run_id)
        automatic_facts = await read_graph_continuation_facts(
            session, run_id, clarification_request_id="answered-after-failure"
        )
    assert failed.status == "failed"
    assert automatic_facts.resume_edge_position is None
    assert dispatches == []

    async with sessions() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = AgentRunnerType.CLI_SUBPROCESS.value
        row.runner_config = {"command": "scripted", "model": "operator-selected"}
        await session.commit()
    async with sessions() as session:
        await GraphRunLifecycleService(session).resume_run(
            run_id, operator_request_id="operator-reopen-failed"
        )
    operator = SignalConsumer(sessions, _create_service, graph_runner=run_driver)
    await operator._process_run(run_id)
    task = operator._graph_driver_tasks.get(run_id)
    assert task is not None
    await asyncio.wait_for(started.wait(), timeout=2)
    assert operator.graph_driver_ownership(run_id).owned is True
    async with sessions() as session:
        reopened = await read_graph_lifecycle_view(session, run_id)
        selected = await WorkflowService(session).get_run(run_id)
        durable = list(
            await session.scalars(select(EventV2Model).where(EventV2Model.aggregate_id == run_id))
        )
        graph_events = await GraphEventStore(session).read_run(run_id)
    assert reopened.status == "active"
    assert selected.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert selected.agent_runner_config == {
        "command": "scripted",
        "model": "operator-selected",
    }
    enqueued = [
        (event.position, json.loads(event.payload))
        for event in durable
        if event.event_type == "signal_enqueued"
    ]
    operator_position, operator_enqueued = next(
        item
        for item in enqueued
        if item[1].get("payload", {}).get("operator_request_id") == "operator-reopen-failed"
    )
    assert operator_enqueued["signal_type"] == "resume"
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
    automatic_obligation = f"signal:{automatic_signal.id}"
    operator_obligation = f"signal:{operator_position}"
    automatic_acceptance = [
        item for item in accepted if item["obligation_id"] == automatic_obligation
    ]
    operator_acceptance = [
        item for item in accepted if item["obligation_id"] == operator_obligation
    ]
    assert len(automatic_acceptance) == 1
    assert automatic_acceptance[0]["signal_type"] == "resume"
    assert automatic_acceptance[0]["enqueued_position"] == automatic_signal.id
    assert automatic_acceptance[0]["payload"] == {
        "source": "clarification_response",
        "clarification_request_id": "answered-after-failure",
        "clarification_pause_position": 41,
        "clarification_pause_obligation_id": "signal:41",
        "expected_pause_reason": "awaiting_user_input",
    }
    assert len(operator_acceptance) == 1
    assert operator_acceptance[0]["signal_type"] == "resume"
    assert operator_acceptance[0]["enqueued_position"] == operator_position
    assert operator_acceptance[0]["payload"] == {"operator_request_id": "operator-reopen-failed"}
    assert [
        (item["obligation_id"], item["status"])
        for item in resolved
        if item["obligation_id"] in {f"signal:{automatic_signal.id}", f"signal:{operator_position}"}
    ] == [
        (f"signal:{automatic_signal.id}", "applied"),
        (f"signal:{operator_position}", "applied"),
    ]
    receipt_rows = [
        event
        for event in durable
        if event.event_type == "graph_lifecycle_obligation_resolved"
        and json.loads(event.payload)["obligation_id"]
        in {automatic_obligation, operator_obligation}
    ]
    assert [json.loads(event.payload)["last_error"] for event in receipt_rows] == [None, None]
    assert [event.position for event in receipt_rows] == sorted(
        event.position for event in receipt_rows
    )
    lifecycle = [event for event in graph_events if event.event_type == "run_lifecycle_changed"]
    assert sum(event.payload.get("to_state") == "failed" for event in lifecycle) == 1
    assert sum(event.payload.get("to_state") == "active" for event in lifecycle) == 1
    release.set()
    await asyncio.wait_for(task, timeout=30)
    assert len(outcomes) == 1


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_completed_graph_rejects_automatic_clarification_without_reopen_or_rearm(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A completed graph consumes stale automatic delivery without generic resume fallthrough."""
    _, sessions = graph_file_db
    repo = tmp_path / "completed-clarification-noop"
    _init_repo(repo)
    run_id = "completed-clarification-noop"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
        dispatch_order=[],
    )
    assert (await driver.run(run_id)).completed is True
    automatic_driver_runs: list[str] = []

    async def observed_driver_run(received_run_id: str) -> None:
        automatic_driver_runs.append(received_run_id)
        await driver.run(received_run_id)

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
async def test_shutdown_auto_resume_is_identified_and_refuses_other_pause_owners(
    graph_file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Reach paused states by kernel commands; automatic requests cannot take manual ownership."""
    from orchestrator.config import AgentRunnerType
    from orchestrator.graph_runtime import read_graph_shutdown_resume_identity

    _, sessions = graph_file_db
    for reason, kind in [
        ("manual_pause", "operator"),
        ("awaiting_clarification", "awaiting_input"),
        ("runner_execution_error", "system_fault"),
        ("graph_blocked", "blocked"),
        ("server_shutdown", "system_shutdown"),
    ]:
        run_id = "shutdown-owner-" + kind
        repo = tmp_path / run_id
        _init_repo(repo)
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        controller = await _seed_active_run(
            sessions, run_id, FixedClock(), SequentialIds(), routine=_routine()
        )
        for _ in range(2):
            await controller.handle_command(
                run_id, await controller.current_position(run_id), "pause", {"trigger": reason}
            )
        async with sessions() as session:
            graph_service = GraphRunLifecycleService(session)
            identity = await read_graph_shutdown_resume_identity(session, run_id)
            if kind != "system_shutdown":
                assert identity is None
                before = await GraphEventStore(session).current_position(run_id)
                assert await graph_service.enqueue_shutdown_resume(run_id) is False
                assert await GraphEventStore(session).current_position(run_id) == before
                continue
            assert identity is not None
            assert await graph_service.enqueue_shutdown_resume(run_id) is True
            assert await graph_service.enqueue_shutdown_resume(run_id) is False
            # A later operator pause overrides the exact automatic request even
            # when the graph was already paused and no new DAG edge was needed.
            queue = SignalQueue(EventSignalTransport(create_wired_event_store_v2(session)))
            await queue.enqueue(run_id, WorkflowSignal.PAUSE, {"reason": "manual_pause"})
            await commit_with_event_outbox(session)
            assert await read_graph_shutdown_resume_identity(session, run_id) is None
        retired_run = "shutdown-retired"
        retired_repo = tmp_path / retired_run
        _init_repo(retired_repo)
        await _create_graph_run(sessions, _routine(), run_id=retired_run, repo=retired_repo)
        retired_controller = await _seed_active_run(
            sessions, retired_run, FixedClock(), SequentialIds(), routine=_routine()
        )
        for _ in range(2):
            await retired_controller.handle_command(
                retired_run,
                await retired_controller.current_position(retired_run),
                "pause",
                {"trigger": "server_shutdown"},
            )
        async with sessions() as session:
            row = await session.get(RunModel, retired_run)
            assert row is not None
            row.runner_type = AgentRunnerType.RETIRED.value
            await session.commit()
            assert (
                await GraphRunLifecycleService(session).enqueue_shutdown_resume(retired_run)
                is False
            )
