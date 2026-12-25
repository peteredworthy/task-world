"""Integration tests for graph compatibility projection endpoints."""

import asyncio
import json

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event, func, insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from orchestrator.api import (
    advance_graph_archival_maintenance_once,
    build_expired_lease_rows,
    get_crash_barrier_status_reader,
    run_graph_startup_recovery_once,
)
from orchestrator.config import AgentRunnerType, RunStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    GraphEventSummaryModel,
    GraphFinalBlockerViewEntryModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphOutboxModel,
    GraphProjectionSnapshotModel,
    GraphRegionViewEntryModel,
    GraphSubmissionGateAuditRepository,
    GraphTopologyViewEntryModel,
    RunModel,
    RunRepository,
    SqliteEventStore,
    create_wired_event_store_v2,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    IdGenerator,
    PatchCommandContext,
    output_record_payloads_view,
    leases_view,
    task_region_id,
)
from orchestrator.state.factory import create_run_from_routine
from tests.run_metadata_fixtures import persist_run_fixture
from orchestrator.graph_runtime import (
    CRASH_BARRIER_AUTHORIZATION,
    CrashBarrierObservation,
    CrashBarrierPlanConfig,
    CrashBarrierPlanState,
    CrashBarrierTarget,
    FileCrashBarrier,
    GraphController,
    GraphEventStore,
    OutboxDispatcher,
    OutboxItem,
    seed_run,
    request_graph_clarification,
    read_graph_clarifications,
)
from orchestrator.workflow import (
    ClarificationQuestion,
    EventSignalTransport,
    GraphRunnerRuntimeObserved,
    GraphSemanticWorkspaceObserved,
    GraphRuntimeReconciled,
    GraphSubmissionGateAudited,
    SignalQueue,
    SignalConsumer,
    WorkflowService,
)
from tests.unit.graph_test_utils import canonical_event_payload


@pytest.mark.slow
def test_expired_lease_health_uses_latest_generation_for_each_node() -> None:
    leases = {
        "expired-old": {
            "node_id": "node-1",
            "execution_id": "execution-old",
            "generation": 1,
            "state": "expired",
        },
        "active-new": {
            "node_id": "node-1",
            "execution_id": "execution-new",
            "generation": 2,
            "state": "active",
        },
        "expired-current": {
            "node_id": "node-2",
            "execution_id": "execution-current",
            "generation": 3,
            "state": "expired",
        },
    }

    rows = build_expired_lease_rows(leases, {"node-2": "lease_expired_without_callback"})

    assert [row.model_dump() for row in rows] == [
        {
            "lease_id": "expired-current",
            "node_id": "node-2",
            "reason": "lease_expired_without_callback",
        }
    ]


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-api-test",
            "name": "Graph API Test Routine",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Do one thing",
                            "task_context": "Exercise graph projections.",
                            "requirements": [
                                {
                                    "id": "req-1",
                                    "desc": "The implementation is correct.",
                                }
                            ],
                            "verifier": {
                                "rubric": [
                                    {
                                        "id": "req-1",
                                        "text": "The implementation is correct.",
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )


def _event(event_type: str, payload: dict[str, Any]) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{uuid4().hex}",
        run_id="placeholder",
        position=-1,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=canonical_event_payload(event_type, payload),
    )


def _verifier_node_created(node_id: str) -> EventEnvelope:
    return _event(
        "node_created",
        {
            "node_id": node_id,
            "kind": "verifier",
            "role": "verifier",
            "state": "completed",
            "task_region_id": task_region_id("step-1", "task-1"),
            "step_id": "step-1",
            "task_id": "task-1",
        },
    )


def _verification_report_accepted(
    *,
    node_id: str,
    candidate_id: str,
    record_id: str,
    outcome: str,
    value: dict[str, Any] | None = None,
) -> EventEnvelope:
    return _event(
        "output_record_accepted",
        {
            "record_id": record_id,
            "record_kind": "verification",
            "record_type": "verification_report",
            "producer_node_id": node_id,
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": candidate_id,
            "outcome": outcome,
            "value": value or {"outcome": outcome, "grades": []},
        },
    )


class _RunSeedIdGenerator:
    def __init__(self, run_id: str) -> None:
        self._run_id = run_id.replace("-", "")
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{self._run_id}-{prefix}-{self._next}"
        self._next += 1
        return value


class _RecordingOutboxExecutor:
    def __init__(self) -> None:
        self.event_ids: list[str] = []

    async def dispatch(self, item: OutboxItem) -> None:
        self.event_ids.append(item.event_id)


class _AlwaysFailingOutboxExecutor:
    def __init__(self) -> None:
        self.event_ids: list[str] = []

    async def dispatch(self, item: OutboxItem) -> None:
        self.event_ids.append(item.event_id)
        raise RuntimeError("agent dispatch exploded")


async def _save_manual_graph_run(app: Any, run_id: str) -> None:
    run = create_run_from_routine(
        _routine(),
        repo_name=f"graph-api-manual-repo-{run_id}",
        source_branch="main",
    )
    run.id = run_id

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()


@pytest.mark.slow
async def test_crash_barrier_http_readback_uses_exact_durable_run_state(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
    tmp_path: Path,
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "crash-barrier-http-readback"
    await _save_manual_graph_run(app, run_id)
    state_dir = tmp_path / "crash-barrier-http"
    config = CrashBarrierPlanConfig(
        schema_version=2,
        authorization=CRASH_BARRIER_AUTHORIZATION,
        run_id=run_id,
        nonce="crash_barrier_http_nonce",
        target=CrashBarrierTarget(kind="worker", semantic_stage="effectful_batch"),
        slots=("after_staging_pre_witness", "after_witness_pre_finalization"),
    )
    writer = FileCrashBarrier(config, state_dir=state_dir)
    observation = CrashBarrierObservation(
        run_id=run_id,
        node_id="effectful-worker",
        execution_id="execution-1",
        lease_id="lease-1",
        lease_generation=1,
        node_kind="worker",
        node_role="builder",
        semantic_stage="effectful_batch",
        point="after_staging_pre_witness",
        attempt_state="submission_staged",
    )
    wait_task = asyncio.create_task(
        writer.wait_if_armed(
            run_id=run_id,
            execution_id=observation.execution_id,
            point=observation.point,
            observation=observation,
        )
    )
    try:
        for _ in range(200):
            state = writer.read_status()
            if isinstance(state, CrashBarrierPlanState) and state.slots[0].status == "reached":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("crash barrier did not reach slot 1")

        app.dependency_overrides[get_crash_barrier_status_reader] = lambda: FileCrashBarrier(
            config, state_dir=state_dir
        )
        response = await client.get(f"/api/runs/{run_id}/graph/crash-barrier")

        assert response.status_code == 200
        body = response.json()
        assert body["run_id"] == run_id
        assert body["enabled"] is True
        assert body["state"]["schema_version"] == 2
        assert len(body["state"]["config_hash"]) == 64
        assert len(body["state"]["slots"]) == 2
        assert body["state"]["slots"][0] == {
            "slot": 1,
            "point": "after_staging_pre_witness",
            "status": "reached",
            "node_id": "effectful-worker",
            "execution_id": "execution-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "owner_pid": body["state"]["slots"][0]["owner_pid"],
            "owner_create_time": body["state"]["slots"][0]["owner_create_time"],
            "reached_at": body["state"]["slots"][0]["reached_at"],
            "released_at": None,
        }
        assert body["state"]["slots"][0]["owner_pid"] > 0
        assert "release_token" not in response.text
    finally:
        app.dependency_overrides.pop(get_crash_barrier_status_reader, None)
        state = writer.read_status()
        if isinstance(state, CrashBarrierPlanState) and state.slots[0].status == "reached":
            writer.release(slot=1)
        await wait_task


async def _seed_graph_run(
    app: Any,
    run_id: str,
) -> None:
    clock = FakeClock()
    id_gen: IdGenerator = _RunSeedIdGenerator(run_id)
    routine = _routine()
    repo_name = "graph-api-test-repo"

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    # Seed the projection from compiled routine topology.
    seed = await seed_run(
        session_factory,
        routine,
        run_id=run_id,
        clock=clock,
        id_gen=id_gen,
    )
    assert seed.projection_position > 0

    # Append lifecycle ticks directly through the controller so projection mirrors
    # existing graph-runner execution flow.
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
    accepted = await controller.handle_command(run_id, seed.projection_position, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    await controller.handle_command(
        run_id,
        started.projection_position,
        "schedule_tick",
        {"max_grants": 1, "lease_seconds": 60},
    )

    run = create_run_from_routine(routine, repo_name=repo_name, source_branch="main")
    run.id = run_id
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()


@pytest.mark.slow
async def test_graph_api_readback_ignores_stale_workflow_status(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-api-stale-workflow-status"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED.value
        run.pause_reason = "stale_workflow_pause"
        run.last_error = "stale workflow error"
        await session.commit()

    detail = await client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "active"
    assert detail.json()["pause_reason"] is None
    assert detail.json()["last_error"] is None
    assert "pause" in detail.json()["available_actions"]

    active_list = await client.get("/api/runs", params={"status": "active"})
    assert active_list.status_code == 200
    assert run_id in {run["id"] for run in active_list.json()["runs"]}
    cancelled_list = await client.get("/api/runs", params={"status": "cancelled"})
    assert cancelled_list.status_code == 200
    assert run_id not in {run["id"] for run in cancelled_list.json()["runs"]}

    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.status_code == 200
    assert graph.json()["run_state"] == "active"

    digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
    assert digest.status_code == 200
    assert digest.json()["status"] == "active"
    assert digest.json()["run_summary"]["pause_reason"] is None
    assert "last_error:stale workflow error" not in digest.json()["blockers"]

    invalid_resume = await client.post(f"/api/runs/{run_id}/resume")
    assert invalid_resume.status_code == 409

    # Exercise the production durable signal transport through the exact HTTP route.
    app.state.signal_transport = None
    pause = await client.post(f"/api/runs/{run_id}/pause")
    assert pause.status_code == 202, pause.text
    async with app.state.session_factory() as session:
        signals = (
            (
                await session.execute(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_enqueued",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert any(json.loads(signal.payload)["signal_type"] == "pause" for signal in signals)


@pytest.mark.slow
async def test_graph_operator_reopen_api_enqueues_authorized_identity_with_stale_row(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-api-operator-reopen-stale-row"
    await _seed_graph_run(app, run_id)
    controller = GraphController(
        app.state.session_factory, FakeClock(), _RunSeedIdGenerator(run_id)
    )
    await controller.handle_command(
        run_id, await controller.current_position(run_id), "fail", {"reason": "test failure"}
    )
    async with app.state.session_factory() as session:
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.DRAFT.value
        run.runner_type = AgentRunnerType.CODEX_SERVER.value
        await session.commit()

    detail = await client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "failed"
    assert detail.json()["available_actions"] == ["resume"]

    # This is the exact request emitted by useResumeRun when the user presses Reopen.
    app.state.signal_transport = None
    resume = await client.post(f"/api/runs/{run_id}/resume")
    assert resume.status_code == 202, resume.text
    async with app.state.session_factory() as session:
        signals = (
            (
                await session.execute(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_enqueued",
                    )
                )
            )
            .scalars()
            .all()
        )
    reopen_signals = [
        json.loads(signal.payload)
        for signal in signals
        if json.loads(signal.payload)["signal_type"] == "resume"
    ]
    assert len(reopen_signals) == 1
    assert reopen_signals[0]["payload"]["operator_request_id"]


@pytest.mark.slow
async def test_graph_startup_rearms_active_graph_despite_stale_cancelled_row(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    _client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-startup-stale-workflow-row"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED.value
        await session.commit()

    class RecordingGraphArmer:
        def __init__(self) -> None:
            self.armed: list[str] = []

        async def arm_graph_run(self, target_run_id: str) -> bool:
            self.armed.append(target_run_id)
            return True

    armer = RecordingGraphArmer()
    app.state.signal_consumer = armer
    await run_graph_startup_recovery_once(app)
    assert armer.armed == [run_id]


@pytest.mark.slow
async def test_graph_destructive_controls_ignore_stale_completed_workflow_row(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-controls-stale-completed-row"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.COMPLETED.value
        await session.commit()

    delete = await client.delete(f"/api/runs/{run_id}")
    assert delete.status_code == 409
    merge_back = await client.post(f"/api/runs/{run_id}/merge-back")
    assert merge_back.status_code == 409
    assert "active" in str(merge_back.json()["detail"])
    recover = await client.post(
        f"/api/runs/{run_id}/recover",
        json={"target_task_id": "missing"},
    )
    assert recover.status_code == 404


@pytest.mark.graph_qualification
async def test_graph_pending_clarification_uses_canonical_graph_lifecycle(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-pending-action-canonical-lifecycle"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        task_id = "task-1"
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED.value
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        asking_lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == "worker-step-1-task-1"
        )
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id="worker-step-1-task-1",
            task_id=task_id,
            step_id="step-1",
            execution_id=asking_lease.execution_id,
            attempt_num=1,
            request_id="graph-pending-clarification",
            questions=[
                ClarificationQuestion(
                    id="question-1",
                    question="Which path should the run take?",
                    context="Select a direction for the worker.",
                    options=["A", "B"],
                )
            ],
            requested_at=FakeClock().now(),
        )
        await session.commit()

    # A paused worker may release its old lease without replacing its execution.
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            await store.current_position(run_id),
            [
                _event("run_lifecycle_changed", {"to_state": "paused"}),
                _event("lease_released", {"lease_id": asking_lease.lease_id}),
            ],
        )
        await session.commit()

    actions = await client.get(f"/api/runs/{run_id}/pending-actions")
    assert actions.status_code == 200
    assert [action["task_id"] for action in actions.json()] == [task_id]
    create_from_legacy_task = await client.post(
        f"/api/runs/{run_id}/tasks/{task_id}/clarifications",
        json={"questions": []},
    )
    assert create_from_legacy_task.status_code == 405
    detail = await client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["pending_action_count"] == 1
    assert detail.json()["pending_action_task_id"] == task_id
    fleet = await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    assert fleet.json()["runs"][0]["pending_action_type"] == "clarification"
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert digest["pending_action_count"] == 1
    assert digest["pending_actions"][0]["clarification_request_id"] == "graph-pending-clarification"
    assert "pending_action:clarification" in digest["blockers"]
    answered = await client.post(
        f"/api/runs/{run_id}/tasks/{task_id}/clarifications/graph-pending-clarification/respond",
        json={"answers": [{"question_id": "question-1", "free_text": "A"}]},
    )
    assert answered.status_code == 200, answered.text
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).json() == []
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert digest["pending_action_count"] == 0
    assert "pending_action:clarification" not in digest["blockers"]
    listed = await client.get("/api/runs")
    assert listed.status_code == 200
    listed_run = next(run for run in listed.json()["runs"] if run["id"] == run_id)
    assert listed_run["pending_action_count"] == 0


@pytest.mark.graph_qualification
async def test_cancelled_run_does_not_request_unanswered_clarification(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-cancelled-unanswered-clarification"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        task_id = "task-1"
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED.value
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        asking_lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == "worker-step-1-task-1"
        )
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id="worker-step-1-task-1",
            task_id=task_id,
            step_id="step-1",
            execution_id=asking_lease.execution_id,
            attempt_num=1,
            request_id="graph-pending-clarification",
            questions=[
                ClarificationQuestion(
                    id="question-1",
                    question="Which path should the run take?",
                    context="Select a direction for the worker.",
                    options=["A", "B"],
                )
            ],
            requested_at=FakeClock().now(),
        )
        await session.commit()

    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        await store.append_events(
            run_id, position, [_event("run_lifecycle_changed", {"to_state": "cancelled"})]
        )
        await session.commit()
    fleet = (
        await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    ).json()
    assert fleet["total_count"] == 0
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).json() == []
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert digest["pending_action_count"] == 0
    assert digest["pending_actions"] == []

    answered = await client.post(
        f"/api/runs/{run_id}/tasks/{task_id}/clarifications/graph-pending-clarification/respond",
        json={"answers": [{"question_id": "question-1", "free_text": "A"}]},
    )
    assert answered.status_code == 409


@pytest.mark.graph_qualification
async def test_superseded_execution_does_not_request_unanswered_clarification(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-superseded-unanswered-clarification"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        task_id = "task-1"
        run = await session.get(RunModel, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED.value
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        asking_lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == "worker-step-1-task-1"
        )
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id="worker-step-1-task-1",
            task_id=task_id,
            step_id="step-1",
            execution_id=asking_lease.execution_id,
            attempt_num=1,
            request_id="graph-pending-clarification",
            questions=[
                ClarificationQuestion(
                    id="question-1",
                    question="Which path should the run take?",
                    context="Select a direction for the worker.",
                    options=["A", "B"],
                )
            ],
            requested_at=FakeClock().now(),
        )
        await session.commit()

    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        await store.append_events(
            run_id,
            position,
            [
                _event("lease_released", {"lease_id": asking_lease.lease_id}),
                _event(
                    "lease_granted",
                    {
                        "lease_id": "replacement-lease",
                        "node_id": "worker-step-1-task-1",
                        "generation": asking_lease.generation + 1,
                        "execution_id": "replacement-execution",
                    },
                ),
            ],
        )
        await session.commit()
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).json() == []
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            await store.current_position(run_id),
            [_event("lease_released", {"lease_id": "replacement-lease"})],
        )
        await session.commit()
    fleet = (
        await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    ).json()
    assert fleet["total_count"] == 0
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).json() == []
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert digest["pending_action_count"] == 0
    assert digest["pending_actions"] == []
    detail = (await client.get(f"/api/runs/{run_id}")).json()
    assert detail["pending_action_count"] == 0
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).json() == []
    answered = await client.post(
        f"/api/runs/{run_id}/tasks/{task_id}/clarifications/graph-pending-clarification/respond",
        json={"answers": [{"question_id": "question-1", "free_text": "A"}]},
    )
    assert answered.status_code == 409


@pytest.mark.graph_qualification
async def test_pending_clarifications_match_replacements_by_node_and_execution(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    from orchestrator.graph_runtime.clarifications import read_pending_graph_clarifications

    _, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-multiple-clarification-ownership"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        projection, _, _ = await store.load_projection_with_tail(run_id)
        lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == "worker-step-1-task-1"
        )
        questions = [ClarificationQuestion(id="q", question="Which path?", options=["A", "B"])]
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id=lease.node_id,
            task_id="task-1",
            step_id="step-1",
            execution_id=lease.execution_id,
            attempt_num=1,
            request_id="request-old",
            questions=questions,
            requested_at=FakeClock().now(),
        )
        await store.append_events(
            run_id,
            await store.current_position(run_id),
            [
                _event(
                    "node_created",
                    {
                        "node_id": "other-node",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "task-2"),
                        "step_id": "step-1",
                        "task_id": "task-2",
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "lease_id": "other-lease",
                        "node_id": "other-node",
                        "generation": 1,
                        "execution_id": "other-execution",
                    },
                ),
                _event(
                    "clarification_requested",
                    {
                        "request_id": "request-other",
                        "node_id": "other-node",
                        "task_id": "task-2",
                        "step_id": "step-1",
                        "execution_id": "other-execution",
                        "attempt_num": 1,
                        "questions": [question.model_dump(mode="json") for question in questions],
                    },
                ),
                _event("lease_released", {"lease_id": lease.lease_id}),
                _event(
                    "lease_granted",
                    {
                        "lease_id": "replacement",
                        "node_id": lease.node_id,
                        "generation": lease.generation + 1,
                        "execution_id": "replacement-execution",
                    },
                ),
                _event("lease_released", {"lease_id": "replacement"}),
                _event("lease_released", {"lease_id": "other-lease"}),
            ],
        )
        await session.commit()
        pending = await read_pending_graph_clarifications(session, run_id)
        assert [item.request_id for item in pending] == ["request-other"]


async def _seed_control_topology_graph_run(app: Any, run_id: str) -> None:
    await _save_manual_graph_run(app, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "worker-control",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "task-1",
                "command_definition": {
                    "id": "worker-command",
                    "cmd": "uv run pytest tests/unit/test_graph_scheduler_view.py -q",
                    "source": "test",
                },
            },
        ),
        _event(
            "node_authority_changed",
            {
                "node_id": "worker-control",
                "authority": {
                    "resource_claims": [{"mode": "write", "scope": "paths", "paths": ["src/"]}],
                    "allowed_actions": ["submit", "record_heartbeat"],
                    "preconditions": ["candidate_bound", "no_active_conflicts"],
                },
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-control",
                "kind": "verifier",
                "role": "verifier",
                "state": "ready",
                "task_region_id": "task-1",
            },
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-control-candidate",
                "from_node_id": "worker-control",
                "from_port": "candidate",
                "to_node_id": "verifier-control",
                "to_port": "candidate_under_test",
                "required": True,
                "dependency_type": "input_binding",
                "binding_policy": "bind_latest",
                "freshness_policy": "latest_only",
                "prompt_hydration_policy": "artifact_reference",
                "metadata": {"purpose": "verify bound candidate"},
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-control",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-control",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-control",
                "value": {"summary": "control readback candidate"},
            },
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-control-candidate",
                "to_node_id": "verifier-control",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-control"],
                "bound_at_position": 0,
                "trigger": "record_accepted",
            },
        ),
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()


async def _seed_callback_lifecycle_graph_run(app: Any, run_id: str) -> None:
    await _save_manual_graph_run(app, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {"node_id": "worker-callback", "kind": "worker", "state": "running"},
        ),
        _event(
            "lease_granted",
            {
                "node_id": "worker-callback",
                "lease_id": "lease-callback",
                "generation": 1,
                "execution_id": "exec-callback",
                "expires_at": "2026-01-01T00:01:00+00:00",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "artifact-callback",
                "record_kind": "graph_record",
                "record_type": "artifact_reference",
                "producer_node_id": "worker-callback",
                "port": "artifact",
                "schema": "ContextArtifact",
                "value": {
                    "artifact_id": "stdout",
                    "artifact_type": "agent_output",
                    "uri": "artifacts/stdout.txt",
                },
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "failure-callback",
                "record_kind": "graph_record",
                "record_type": "failure_record",
                "producer_node_id": "worker-callback",
                "port": "failure_record",
                "schema": "FailureRecord",
                "value": {
                    "failed_node_id": "worker-callback",
                    "phase": "runtime",
                    "error_class": "agent_error",
                    "retryable": True,
                },
            },
        ),
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    controller = GraphController(
        session_factory,
        FakeClock(),
        _RunSeedIdGenerator(run_id),
        auto_dispatch=False,
    )
    heartbeat = await controller.handle_command(
        run_id,
        len(events),
        "record_heartbeat",
        {
            "lease_id": "lease-callback",
            "node_id": "worker-callback",
            "generation": 1,
            "ttl_seconds": 120,
        },
    )
    await controller.handle_command(run_id, heartbeat.projection_position, "cancel")


async def _seed_rejected_patch_graph_run(app: Any, run_id: str) -> None:
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    controller = GraphController(
        session_factory,
        FakeClock(),
        _RunSeedIdGenerator(run_id),
        auto_dispatch=False,
    )
    await controller.handle_command(
        run_id,
        0,
        "submit_patch",
        {
            "patch_id": "patch-bad-request",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "gate-review",
                        "kind": "human_gate",
                        "state": "planned",
                        "decision_request": {
                            "decision_type": "approval",
                            "options": ["approve"],
                            "default_option": "reject",
                            "consequence_summary": "Review graph expansion.",
                        },
                    },
                }
            ],
        },
        context=PatchCommandContext(
            run_id=run_id,
            current_graph_position=0,
            proposed_by_node_id="planner-1",
            actor_role="planner",
        ),
    )


async def _seed_worker_verifier_cycle(app: Any, run_id: str) -> None:
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    clock = FakeClock()
    id_gen: IdGenerator = _RunSeedIdGenerator(run_id)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
    async with session_factory() as session:
        events = await GraphEventStore(session).read_run(run_id)
    position = max(event.position for event in events)
    worker_lease = next(event for event in events if event.event_type == "lease_granted")
    worker_node = str(worker_lease.payload["node_id"])
    worker_created = next(
        event
        for event in events
        if event.event_type == "node_created" and event.payload.get("node_id") == worker_node
    )
    requirement_id = next(
        record.value.id
        for record in output_record_payloads_view(await controller.read_projection(run_id)).values()
        if record.record_type == "requirement_record"
    )
    candidate_id = str(worker_created.payload["candidate_id"])
    task_region_id = str(worker_created.payload["task_region_id"])
    attempt_number = int(worker_created.payload["attempt_number"])

    acknowledged = await controller.handle_command(
        run_id,
        position,
        "acknowledge_start",
        {
            "node_id": worker_node,
            "lease_id": worker_lease.payload["lease_id"],
            "lease_generation": worker_lease.payload["generation"],
            "execution_id": worker_lease.payload["execution_id"],
        },
    )
    file_state_record_id = f"fs-{worker_node}"
    async with session_factory() as session:
        file_state_events = await GraphEventStore(session).append_events(
            run_id,
            acknowledged.projection_position,
            [
                _event(
                    "file_state_accepted",
                    {
                        "record_id": file_state_record_id,
                        "record_kind": "file_state",
                        "record_type": "file_state",
                        "snapshot_id": f"snapshot-{worker_node}",
                        "base_snapshot_id": worker_lease.payload["base_snapshot_id"],
                        "producer_node_id": worker_node,
                        "candidate_id": candidate_id,
                        "task_region_id": task_region_id,
                        "verdict": "captured",
                        "tracked": [
                            {
                                "path": "src/app.py",
                                "status": "modified",
                                "classification": "source",
                            }
                        ],
                        "residue": [
                            {
                                "path": "tmp/output.log",
                                "classification": "test_artifact",
                                "needs_gatekeeper": False,
                            }
                        ],
                    },
                )
            ],
        )
        await session.commit()
    completed_worker = await controller.handle_command(
        run_id,
        file_state_events[-1].position,
        "submit_callback",
        {
            "node_id": worker_node,
            "execution_id": worker_lease.payload["execution_id"],
            "lease_id": worker_lease.payload["lease_id"],
            "lease_generation": worker_lease.payload["generation"],
            "base_snapshot_id": worker_lease.payload["base_snapshot_id"],
            "observed_graph_position": file_state_events[-1].position,
            "idempotency_key": f"callback-{worker_node}",
            "complete_node": False,
            "payload": {
                "payload_hash": f"hash-{worker_node}",
                "output_records": [
                    {
                        "record_id": candidate_id,
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": worker_node,
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": candidate_id,
                        "task_region_id": task_region_id,
                        "attempt_number": attempt_number,
                        "file_state_record_ids": [file_state_record_id],
                        "value": {
                            "summary": "worker output",
                            "file_state_record_ids": [file_state_record_id],
                        },
                    },
                ],
            },
        },
    )
    async with session_factory() as session:
        stored_events = await GraphEventStore(session).append_events(
            run_id,
            completed_worker.projection_position,
            [
                _event(
                    "node_state_changed",
                    {
                        "node_id": worker_node,
                        "new_state": "completed",
                        "trigger": "callback_accepted",
                    },
                ),
                _event("lease_released", {"lease_id": worker_lease.payload["lease_id"]}),
            ],
        )
        await session.commit()
    scheduled_verifier = await controller.handle_command(
        run_id,
        stored_events[-1].position,
        "schedule_tick",
        {"max_grants": 1, "lease_seconds": 60},
    )
    verifier_lease = next(
        event for event in scheduled_verifier.events if event.event_type == "lease_granted"
    )
    verifier_node = str(verifier_lease.payload["node_id"])
    acknowledged_verifier = await controller.handle_command(
        run_id,
        scheduled_verifier.projection_position,
        "acknowledge_start",
        {
            "node_id": verifier_node,
            "lease_id": verifier_lease.payload["lease_id"],
            "lease_generation": verifier_lease.payload["generation"],
            "execution_id": verifier_lease.payload["execution_id"],
        },
    )
    await controller.handle_command(
        run_id,
        acknowledged_verifier.projection_position,
        "submit_callback",
        {
            "node_id": verifier_node,
            "execution_id": verifier_lease.payload["execution_id"],
            "lease_id": verifier_lease.payload["lease_id"],
            "lease_generation": verifier_lease.payload["generation"],
            "base_snapshot_id": verifier_lease.payload["base_snapshot_id"],
            "observed_graph_position": acknowledged_verifier.projection_position,
            "idempotency_key": f"callback-{verifier_node}",
            "payload": {
                "payload_hash": f"hash-{verifier_node}",
                "output_records": [
                    {
                        "record_id": f"verification-{candidate_id}",
                        "record_kind": "verification",
                        "record_type": "verification_report",
                        "producer_node_id": verifier_node,
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": candidate_id,
                        "outcome": "passed",
                        "evidence": {"summary": "looks good"},
                        "value": {
                            "outcome": "passed",
                            "grades": [
                                {
                                    "requirement_id": requirement_id,
                                    "grade": "A",
                                    "reason": "candidate satisfies requirement",
                                }
                            ],
                        },
                    }
                ],
            },
        },
    )


@pytest.mark.slow
async def test_graph_projection_empty_for_non_graph_run(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"legacy-run-{uuid4().hex[:8]}"
    run = create_run_from_routine(
        _routine(),
        repo_name="graph-api-legacy-repo",
        source_branch="main",
    )
    run.id = run_id
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph")
    assert response.status_code == 200
    projection = response.json()
    assert projection["run_id"] == run_id
    assert projection["event_count"] == 0
    assert projection["run_state"] is None
    assert projection["node_states"] == {}
    assert projection["task_states"] == {}
    assert projection["leases"] == {}
    assert projection["ready_nodes"] == []


@pytest.mark.slow
async def test_graph_health_returns_not_found_for_a_missing_run(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, _app = _shared_app_fixture

    response = await client.get("/api/runs/no-such-run/graph/health")

    assert response.status_code == 404


@pytest.mark.slow
async def test_graph_health_returns_an_empty_bounded_snapshot_for_a_saved_run(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-empty-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)

    response = await client.get(f"/api/runs/{run_id}/graph/health")

    assert response.status_code == 200
    health = response.json()
    assert health["run_id"] == run_id
    assert health["event_count"] == 0
    assert health["status"] == "empty"
    assert health["health_status"] == health["facts_status"] == "complete"
    assert health["unavailable_checks"] == []
    assert all(value == 0 for value in health["counts"].values())
    assert health["detail_meta"] == {}


@pytest.mark.slow
async def test_gate_ownership_activity_summary_omits_raw_command(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-gate-activity-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        await SqliteEventStore(session).append(
            GraphSubmissionGateAudited(
                run_id=run_id,
                node_id="worker-1",
                execution_id="execution-1",
                phase="gate_ownership",
                base_snapshot_id="snapshot-1",
                base_tree_sha="a" * 40,
                status="cleanup_denied",
                report={
                    "state": "cleanup_denied",
                    "command": "echo TASK_WORLD_ACTIVITY_PRIVATE_TOKEN",
                    "reason": "Permission denied stopping the gate process group",
                },
            )
        )
        await session.commit()

    response = await client.get(
        f"/api/runs/{run_id}/activity?event_type=graph_submission_gate_audited"
        "&limit=50&payload_mode=summary"
    )
    assert response.status_code == 200
    assert "TASK_WORLD_ACTIVITY_PRIVATE_TOKEN" not in response.text
    report = response.json()["events"][0]["payload"]["report"]
    assert report["state"] == "cleanup_denied"
    assert "Permission denied" in report["reason"]


@pytest.mark.slow
async def test_runtime_health_reads_bounded_canonical_facts_without_process_state(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-runtime-health-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    timestamp = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        store = SqliteEventStore(session)
        await store.append(
            GraphRuntimeReconciled(
                run_id=run_id,
                timestamp=timestamp,
                graph_position=41,
                progress_fingerprint="durable-semantic-progress",
                no_progress_attempts=2,
                driver_generation=5,
                driver_state="missing",
                action="stalled_submission_rearmed",
                stalled_execution_id="exec-stalled",
                staged_count=1,
                active_lease_count=1,
                expired_lease_count=1,
                root_error="runner completion witness missing",
            )
        )
        await store.append(
            GraphSubmissionGateAudited(
                run_id=run_id,
                timestamp=timestamp,
                node_id="worker-1",
                execution_id="exec-stalled",
                phase="submission",
                base_snapshot_id="snapshot-1",
                base_tree_sha="a" * 40,
                candidate_tree_sha="b" * 40,
                status="failed",
                failure_fingerprint="c" * 64,
                report={
                    "results": [
                        {
                            "command": "uv run pytest",
                            "command_sha256": "d" * 64,
                            "source": "project_test_command",
                            "status": "failed",
                            "exit_code": 1,
                            "duration_ms": 25,
                            "stdout_tail": "sensitive bounded diagnostic",
                            "stderr_tail": "failure detail",
                            "stdout_sha256": "e" * 64,
                            "stderr_sha256": "f" * 64,
                            "stdout_bytes": 28,
                            "stderr_bytes": 14,
                            "stdout_truncated": False,
                            "stderr_truncated": False,
                        }
                    ]
                },
            )
        )
        await store.append(
            GraphRunnerRuntimeObserved(
                run_id=run_id,
                timestamp=timestamp,
                node_id="worker-1",
                execution_id="exec-stalled",
                lease_id="lease-1",
                lease_generation=2,
                runner_type="cli_subprocess",
                state="missing",
                pid=12345,
                process_create_time=123.5,
                command_sha256="1" * 64,
                reason="verified child identity disappeared",
                root_error="verified child identity disappeared",
            )
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")

    assert response.status_code == 200
    health = response.json()
    assert health["driver"] == {
        "observed_position": 41,
        "last_progress_at": timestamp.isoformat(),
        "last_reconciled_at": timestamp.isoformat(),
        "no_progress_attempts": 2,
        "generation": 5,
        "state": "missing",
        "last_action": "stalled_submission_rearmed",
        "stalled_execution_id": "exec-stalled",
        "stall_deadline_at": None,
        "expired_lease_count": 1,
        "root_error": "runner completion witness missing",
    }
    assert len(health["gate_audits"]) == 1
    assert health["gate_audits"][0]["status"] == "failed"
    assert health["gate_audits"][0]["durable_audit_reference"].startswith(f"graph-event:{run_id}:")
    assert health["gate_audits"][0]["commands"][0]["stdout_sha256"] == "e" * 64
    assert "sensitive bounded diagnostic" not in response.text
    assert health["runner_runtime"] == [
        {
            "timestamp": "2026-09-02T12:00:00Z",
            "node_id": "worker-1",
            "execution_id": "exec-stalled",
            "lease_id": "lease-1",
            "lease_generation": 2,
            "runner_type": "cli_subprocess",
            "state": "missing",
            "pid": 12345,
            "process_create_time": 123.5,
            "command_sha256": "1" * 64,
            "reason": "verified child identity disappeared",
            "root_error": "verified child identity disappeared",
        }
    ]
    assert health["runner_runtime_truncated"] is False


@pytest.mark.graph_qualification
async def test_runtime_health_pages_gate_results_past_ownership_and_partial_projection(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"gate-audit-pages-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)

    def audit(phase: str, status: str) -> GraphSubmissionGateAudited:
        return GraphSubmissionGateAudited(
            run_id=run_id,
            node_id="worker-1",
            execution_id="execution-1",
            phase=phase,
            base_snapshot_id="baseline",
            base_tree_sha="a" * 40,
            status=status,
            report={"state": status} if phase == "gate_ownership" else {"results": []},
        )

    baseline = audit("baseline", "passed")
    failure = audit("submission", "failed")
    events = (
        [audit("gate_ownership", "started") for _ in range(12)]
        + [baseline]
        + [audit("gate_ownership", "workspace_settled") for _ in range(12)]
        + [failure]
    )
    async with app.state.session_factory() as session:
        stored = await SqliteEventStore(session).append(events)
        # A partially rebuilt disposable projection can contain some events
        # without the later canonical result.
        for index in (0, 12):
            event = events[index]
            await GraphSubmissionGateAuditRepository(session).append(
                canonical_position=stored[index].position,
                run_id=event.run_id,
                node_id=event.node_id,
                execution_id=event.execution_id,
                phase=event.phase,
                base_snapshot_id=event.base_snapshot_id,
                base_tree_sha=event.base_tree_sha,
                candidate_tree_sha=event.candidate_tree_sha,
                status=event.status,
                failure_fingerprint=event.failure_fingerprint,
                report=event.report,
                created_at=event.timestamp,
            )
        await session.commit()

    first = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")
    assert first.status_code == 200
    first_page = first.json()
    assert [(row["phase"], row["status"]) for row in first_page["gate_audits"]] == [
        ("baseline", "passed")
    ]
    assert first_page["next_gate_audit_cursor"] == stored[12].position

    second = await client.get(
        f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1"
        f"&gate_cursor={first_page['next_gate_audit_cursor']}"
    )
    assert second.status_code == 200
    assert [(row["phase"], row["status"]) for row in second.json()["gate_audits"]] == [
        ("submission", "failed")
    ]
    assert second.json()["gate_audits"][0]["durable_audit_reference"] == (
        f"graph-event:{run_id}:{stored[-1].position}"
    )

    activity = await client.get(
        f"/api/runs/{run_id}/activity?event_type=graph_submission_gate_audited&limit=50"
    )
    assert activity.status_code == 200
    assert any(row["payload"]["phase"] == "gate_ownership" for row in activity.json()["events"])


@pytest.mark.graph_qualification
async def test_runtime_health_exposes_current_gate_cleanup_denial_before_old_audits(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"gate-cleanup-visibility-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    node_id = lease["node_id"]
    execution_id = lease["execution_id"]
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    async def append_audit(
        *, owner: str, execution: str, phase: str, status: str, attention: bool = False
    ) -> None:
        async with factory() as session:
            await SqliteEventStore(session).append(
                GraphSubmissionGateAudited(
                    run_id=run_id,
                    node_id=owner,
                    execution_id=execution,
                    phase=phase,
                    base_snapshot_id="baseline",
                    base_tree_sha="a" * 40,
                    status=status,
                    report={
                        "phase": "baseline",
                        "state": status,
                        "reason": "Permission denied while stopping gate process group",
                        "process_group_id": 2468,
                        "command": "SECRET_SHOULD_NOT_BE_EXPOSED",
                        "checkout": "/tmp/orchestrator-submission-gate-example/snapshot",
                        "operator_attention_required": attention,
                    },
                )
            )
            await session.commit()

    for index in range(12):
        await append_audit(
            owner=f"old-{index}", execution=f"old-{index}", phase="baseline", status="passed"
        )
    await append_audit(
        owner="other", execution="not-active", phase="gate_ownership", status="cleanup_denied"
    )
    await append_audit(
        owner=node_id, execution=execution_id, phase="gate_ownership", status="cleanup_denied"
    )

    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert response.status_code == 200
    body = response.json()
    assert len(body["gate_audits"]) == 10
    assert all(row["status"] == "passed" for row in body["gate_audits"])
    assert body["gate_cleanup_issue"] == {
        "node_id": node_id,
        "execution_id": execution_id,
        "phase": "baseline",
        "state": "cleanup_denied",
        "reason": "Permission denied while stopping gate process group",
        "process_group_id": 2468,
        "checkout": "/tmp/orchestrator-submission-gate-example/snapshot",
    }
    assert "SECRET_SHOULD_NOT_BE_EXPOSED" not in json.dumps(body["gate_cleanup_issue"])
    ui_request = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")
    assert ui_request.status_code == 200
    assert len(ui_request.json()["gate_audits"]) == 1
    assert ui_request.json()["gate_cleanup_issue"] == body["gate_cleanup_issue"]
    poll = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert poll.status_code == 200
    assert poll.json() == {
        "gate_cleanup_issue": body["gate_cleanup_issue"],
        "gate_cleanup_issue_status": "complete",
        "semantic_workspace_issues": [],
        "semantic_workspace_issue_status": "complete",
    }
    assert "SECRET_SHOULD_NOT_BE_EXPOSED" not in poll.text

    await append_audit(
        owner=node_id, execution=execution_id, phase="gate_ownership", status="workspace_settled"
    )
    settled = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert settled.status_code == 200
    assert settled.json()["gate_cleanup_issue"] is None

    await append_audit(
        owner=node_id, execution=execution_id, phase="gate_ownership", status="workspace_preparing"
    )
    preparing = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert preparing.status_code == 200
    assert preparing.json()["gate_cleanup_issue"] is None

    await append_audit(
        owner=node_id,
        execution=execution_id,
        phase="gate_ownership",
        status="workspace_preparing",
        attention=True,
    )
    blocked = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert blocked.status_code == 200
    assert blocked.json()["gate_cleanup_issue"] == {
        "node_id": node_id,
        "execution_id": execution_id,
        "phase": "baseline",
        "state": "workspace_preparing",
        "reason": "Temporary workspace preparation did not finish safely; Git or hook processes may still be running.",
        "process_group_id": None,
        "checkout": "/tmp/orchestrator-submission-gate-example/snapshot",
    }

    await append_audit(
        owner=node_id, execution=execution_id, phase="gate_ownership", status="workspace_settled"
    )
    assert (await client.get(f"/api/runs/{run_id}/graph/runtime-health")).json()[
        "gate_cleanup_issue"
    ] is None


@pytest.mark.graph_qualification
async def test_runtime_health_reports_partial_when_current_gate_history_is_not_covered(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"gate-readback-partial-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    def audit(owner: str, execution: str, status: str) -> GraphSubmissionGateAudited:
        return GraphSubmissionGateAudited(
            run_id=run_id,
            node_id=owner,
            execution_id=execution,
            phase="gate_ownership",
            base_snapshot_id="baseline",
            base_tree_sha="a" * 40,
            status=status,
            report={
                "phase": "baseline",
                "state": status,
                "reason": "Permission denied while stopping gate process group",
                "command": "SECRET_IN_GATE_COMMAND",
            },
        )

    stale = audit(lease["node_id"], lease["execution_id"], "workspace_settled")
    denial = audit(lease["node_id"], lease["execution_id"], "cleanup_denied")
    async with factory() as session:
        store = SqliteEventStore(session)
        stored = await store.append(stale)
        await GraphSubmissionGateAuditRepository(session).append(
            canonical_position=stored[0].position,
            run_id=run_id,
            node_id=stale.node_id,
            execution_id=stale.execution_id,
            phase=stale.phase,
            base_snapshot_id=stale.base_snapshot_id,
            base_tree_sha=stale.base_tree_sha,
            candidate_tree_sha=stale.candidate_tree_sha,
            status=stale.status,
            failure_fingerprint=stale.failure_fingerprint,
            report=stale.report,
            created_at=stale.timestamp,
        )
        await store.append(denial)  # A journal rebuild need not have projected this audit.
        await store.append(
            [audit("other", f"old-{index}", "workspace_settled") for index in range(300)]
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")
    assert response.status_code == 200
    assert response.json()["gate_cleanup_issue"] is None
    assert response.json()["gate_cleanup_issue_status"] == "partial"
    assert "SECRET_IN_GATE_COMMAND" not in response.text
    poll = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert poll.json() == {
        "gate_cleanup_issue": None,
        "gate_cleanup_issue_status": "partial",
        "semantic_workspace_issues": [],
        "semantic_workspace_issue_status": "partial",
    }
    assert "SECRET_IN_GATE_COMMAND" not in poll.text

    async with factory() as session:
        await SqliteEventStore(session).append(denial)
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")
    assert response.json()["gate_cleanup_issue_status"] == "complete"
    assert response.json()["gate_cleanup_issue"]["state"] == "cleanup_denied"
    assert "SECRET_IN_GATE_COMMAND" not in response.text
    poll = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert poll.json()["gate_cleanup_issue"]["state"] == "cleanup_denied"
    assert poll.json()["gate_cleanup_issue_status"] == "complete"

    async with factory() as session:
        await SqliteEventStore(session).append(stale)
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health?gate_limit=1")
    assert response.json()["gate_cleanup_issue_status"] == "complete"
    assert response.json()["gate_cleanup_issue"] is None
    poll = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert poll.json() == {
        "gate_cleanup_issue": None,
        "gate_cleanup_issue_status": "complete",
        "semantic_workspace_issues": [],
        "semantic_workspace_issue_status": "partial",
    }


@pytest.mark.graph_qualification
async def test_semantic_workspace_readback_survives_released_lease_and_other_settlement(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"semantic-workspace-released-{uuid4().hex[:8]}"
    await _seed_worker_verifier_cycle(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "released")
    workspace = GraphSemanticWorkspaceObserved(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        lease_id=lease["lease_id"],
        lease_generation=lease["generation"],
        ownership_id="semantic-a",
        state="workspace_ready",
        workspace_root="/tmp/semantic-a",
        checkout="/tmp/semantic-a/snapshot",
    )
    other = workspace.model_copy(
        update={
            "ownership_id": "semantic-b",
            "workspace_root": "/tmp/semantic-b",
            "checkout": "/tmp/semantic-b/snapshot",
        }
    )
    gate_settled = GraphSubmissionGateAudited(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        phase="gate_ownership",
        base_snapshot_id="baseline",
        base_tree_sha="a" * 40,
        status="workspace_settled",
        report={"phase": "submission", "state": "workspace_settled"},
    )
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with factory() as session:
        await SqliteEventStore(session).append(
            [
                workspace,
                other,
                other.model_copy(update={"state": "workspace_settled"}),
                gate_settled,
            ]
        )
        await session.commit()

    poll = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert poll.status_code == 200
    assert poll.json()["semantic_workspace_issue_status"] == "complete"
    assert poll.json()["semantic_workspace_issues"] == [
        {
            "node_id": lease["node_id"],
            "execution_id": lease["execution_id"],
            "lease_id": lease["lease_id"],
            "lease_generation": lease["generation"],
            "ownership_id": "semantic-a",
            "state": "workspace_ready",
            "workspace_root": "/tmp/semantic-a",
            "checkout": "/tmp/semantic-a/snapshot",
            "reason": "Agent workspace ownership or cleanup has not been confirmed.",
        }
    ]
    health = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert health.json()["semantic_workspace_issues"] == poll.json()["semantic_workspace_issues"]
    assert health.json()["semantic_workspace_issue_status"] == "complete"

    async with factory() as session:
        await SqliteEventStore(session).append(
            workspace.model_copy(update={"state": "workspace_settled"})
        )
        await session.commit()
    settled = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert settled.json()["semantic_workspace_issues"] == []
    assert settled.json()["semantic_workspace_issue_status"] == "complete"


@pytest.mark.graph_qualification
async def test_semantic_workspace_readback_requires_exact_active_lease_and_reports_pause(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"semantic-workspace-active-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    workspace = GraphSemanticWorkspaceObserved(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        lease_id=lease["lease_id"],
        lease_generation=lease["generation"],
        ownership_id="active-workspace",
        state="workspace_ready",
        workspace_root="/tmp/active-workspace",
        checkout="/tmp/active-workspace/snapshot",
    )
    stale = workspace.model_copy(
        update={
            "ownership_id": "stale-workspace",
            "lease_generation": lease["generation"] + 1,
            "workspace_root": "/tmp/stale-workspace",
            "checkout": "/tmp/stale-workspace/snapshot",
        }
    )
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with factory() as session:
        await SqliteEventStore(session).append([workspace, stale])
        await session.commit()
    active = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert [row["ownership_id"] for row in active.json()["semantic_workspace_issues"]] == [
        "stale-workspace"
    ]

    controller = GraphController(
        factory, FakeClock(), _RunSeedIdGenerator(run_id), auto_dispatch=False
    )
    async with factory() as session:
        events = await GraphEventStore(session).read_run(run_id)
    await controller.handle_command(run_id, max(event.position for event in events), "pause")
    paused = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert {row["ownership_id"] for row in paused.json()["semantic_workspace_issues"]} == {
        "active-workspace",
        "stale-workspace",
    }


@pytest.mark.graph_qualification
async def test_semantic_workspace_readback_reports_truncated_and_malformed_history(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"semantic-workspace-partial-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    workspace = GraphSemanticWorkspaceObserved(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        lease_id=lease["lease_id"],
        lease_generation=lease["generation"],
        ownership_id="interrupted-workspace",
        state="workspace_cleanup",
        workspace_root="/tmp/interrupted-workspace",
        checkout="/tmp/interrupted-workspace/snapshot",
        reason="Cleanup could not be confirmed.",
        operator_attention_required=True,
    )
    filler = GraphSubmissionGateAudited(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        phase="gate_ownership",
        base_snapshot_id="baseline",
        base_tree_sha="a" * 40,
        status="workspace_settled",
        report={"phase": "submission"},
    )
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with factory() as session:
        await SqliteEventStore(session).append([workspace, *([filler] * 256)])
        await session.commit()
    truncated = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert truncated.json()["semantic_workspace_issues"] == []
    assert truncated.json()["semantic_workspace_issue_status"] == "partial"

    async with factory() as session:
        await SqliteEventStore(session).append(workspace)
        last_version = await session.scalar(
            select(func.max(EventV2Model.version)).where(EventV2Model.aggregate_id == run_id)
        )
        corrupt_payload = workspace.model_dump(mode="json")
        corrupt_payload["state"] = "invalid"
        session.add(
            EventV2Model(
                aggregate_id=run_id,
                event_type=workspace.event_type,
                payload=json.dumps(corrupt_payload),
                timestamp=workspace.timestamp.isoformat(),
                version=(last_version or 0) + 1,
            )
        )
        await session.commit()
    malformed = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
    assert malformed.json()["semantic_workspace_issue_status"] == "partial"
    assert (
        malformed.json()["semantic_workspace_issues"][0]["ownership_id"] == "interrupted-workspace"
    )
    assert (
        malformed.json()["semantic_workspace_issues"][0]["reason"]
        == "Cleanup could not be confirmed."
    )


@pytest.mark.graph_qualification
async def test_runtime_health_gate_lookup_does_not_scan_unrelated_run_history(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"gate-lookup-bounded-{uuid4().hex[:8]}"
    other_run_id = f"gate-lookup-other-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    active = GraphSubmissionGateAudited(
        run_id=run_id,
        node_id=lease["node_id"],
        execution_id=lease["execution_id"],
        phase="gate_ownership",
        base_snapshot_id="baseline",
        base_tree_sha="a" * 40,
        status="cleanup_denied",
        report={"phase": "baseline", "reason": "Permission denied"},
    )
    other = active.model_copy(update={"run_id": other_run_id, "execution_id": "other"})
    same_run_history = active.model_copy(update={"execution_id": "retired"})
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with factory() as session:
        await session.execute(
            insert(EventV2Model),
            [
                {
                    "aggregate_id": other_run_id,
                    "event_type": other.event_type,
                    "payload": other.model_dump_json(),
                    "timestamp": other.timestamp.isoformat(),
                    "version": index + 1,
                }
                for index in range(10_000)
            ],
        )
        stored = await SqliteEventStore(session).append(active)
        await GraphSubmissionGateAuditRepository(session).append(
            canonical_position=stored[0].position,
            run_id=run_id,
            node_id=active.node_id,
            execution_id=active.execution_id,
            phase=active.phase,
            base_snapshot_id=active.base_snapshot_id,
            base_tree_sha=active.base_tree_sha,
            candidate_tree_sha=active.candidate_tree_sha,
            status=active.status,
            failure_fingerprint=active.failure_fingerprint,
            report=active.report,
            created_at=active.timestamp,
        )
        await session.commit()

    async def measured_readback() -> tuple[Any, int]:
        progress_calls = 0

        def count_instructions() -> int:
            nonlocal progress_calls
            progress_calls += 1
            return 0

        async with app.state.engine.connect() as connection:
            driver_connection = (await connection.get_raw_connection()).driver_connection
            await driver_connection.set_progress_handler(count_instructions, 100)
            try:
                response = await client.get(f"/api/runs/{run_id}/graph/gate-cleanup")
            finally:
                await driver_connection.set_progress_handler(None, 0)
        return response, progress_calls

    response, progress_calls = await measured_readback()
    assert response.status_code == 200
    assert response.json()["gate_cleanup_issue"]["state"] == "cleanup_denied"
    assert 0 < progress_calls < 250, (
        f"request executed about {progress_calls * 100} SQLite VM instructions"
    )

    async with factory() as session:
        last_version = await session.scalar(
            select(func.max(EventV2Model.version)).where(EventV2Model.aggregate_id == run_id)
        )
        await session.execute(
            insert(EventV2Model),
            [
                {
                    "aggregate_id": run_id,
                    "event_type": same_run_history.event_type,
                    "payload": same_run_history.model_dump_json(),
                    "timestamp": same_run_history.timestamp.isoformat(),
                    "version": (last_version or 0) + index + 1,
                }
                for index in range(10_000)
            ],
        )
        await SqliteEventStore(session).append(active)
        await session.commit()
    response, progress_calls = await measured_readback()
    assert response.status_code == 200
    assert response.json()["gate_cleanup_issue"]["state"] == "cleanup_denied"
    assert 0 < progress_calls < 250, (
        f"request executed about {progress_calls * 100} SQLite VM instructions"
    )


@pytest.mark.graph_qualification
async def test_runtime_health_exposes_interrupted_checkout_after_graph_pause(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"gate-checkout-interrupted-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    graph = (await client.get(f"/api/runs/{run_id}/graph")).json()
    lease = next(item for item in graph["leases"].values() if item["state"] == "active")
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with factory() as session:
        await SqliteEventStore(session).append(
            GraphSubmissionGateAudited(
                run_id=run_id,
                node_id=lease["node_id"],
                execution_id=lease["execution_id"],
                phase="gate_ownership",
                base_snapshot_id="baseline",
                base_tree_sha="a" * 40,
                status="workspace_cleanup",
                report={
                    "phase": "submission",
                    "state": "workspace_cleanup",
                    "operator_attention_required": False,
                    "checkout": "/tmp/orchestrator-submission-gate-example/snapshot",
                },
            )
        )
        await session.commit()
    active = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert active.status_code == 200
    assert active.json()["gate_cleanup_issue"] is None

    controller = GraphController(
        factory, FakeClock(), _RunSeedIdGenerator(run_id), auto_dispatch=False
    )
    paused = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "pause",
        {"trigger": "graph_writer_not_quiescent"},
    )
    assert not any(event.event_type == "command_rejected" for event in paused.events)
    assert any(event.payload.get("to_state") == "pausing" for event in paused.events), [
        event.payload for event in paused.events
    ]
    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health")
    assert response.status_code == 200
    assert response.json()["gate_cleanup_issue"] == {
        "node_id": lease["node_id"],
        "execution_id": lease["execution_id"],
        "phase": "submission",
        "state": "workspace_cleanup",
        "reason": "Temporary workspace cleanup did not finish safely; Git or hook processes may still be running.",
        "process_group_id": None,
        "checkout": "/tmp/orchestrator-submission-gate-example/snapshot",
    }


@pytest.mark.slow
async def test_runtime_health_normalizes_legacy_runner_observation_through_typed_model(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-runtime-legacy-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    timestamp = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        session.add(
            EventV2Model(
                aggregate_id=run_id,
                event_type="graph_runner_runtime_observed",
                version=2,
                timestamp=timestamp.isoformat(),
                payload=json.dumps(
                    {
                        "event_type": "graph_runner_runtime_observed",
                        "timestamp": timestamp.isoformat(),
                        "run_id": run_id,
                        "node_id": "worker-legacy",
                        "execution_id": "execution-legacy",
                        "lease_id": "lease-legacy",
                        "lease_generation": 1,
                        "runner_type": "cli_subprocess",
                        "state": "alive",
                    }
                ),
            )
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/runtime-health")

    assert response.status_code == 200
    runtime = response.json()["runner_runtime"]
    assert len(runtime) == 1
    assert runtime[0]["state"] == "invalid_metadata"
    assert runtime[0]["pid"] is None
    assert runtime[0]["process_create_time"] is None
    assert runtime[0]["command_sha256"] is None
    assert runtime[0]["root_error"] == runtime[0]["reason"]
    assert "legacy alive" in runtime[0]["reason"]


@pytest.mark.slow
async def test_graph_health_reduces_current_typed_events_to_compact_operator_facts(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-populated-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "verifier-expired",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "task_region_id": task_region_id("step-1", "task-1"),
                "step_id": "step-1",
                "task_id": "task-1",
            },
        ),
        _verifier_node_created("verifier-pass"),
        _event(
            "node_created",
            {
                "node_id": "review-final",
                "kind": "review",
                "role": "invariant",
                "state": "blocked",
                "task_region_id": task_region_id("step-1", "task-1"),
                "step_id": "step-1",
                "task_id": "task-1",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "gate-human",
                "kind": "gate",
                "role": "approval",
                "state": "blocked",
                "gate_type": "human_approval",
                "task_region_id": task_region_id("step-1", "task-1"),
                "step_id": "step-1",
                "task_id": "task-1",
            },
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-expired",
                "node_id": "verifier-expired",
                "generation": 1,
                "execution_id": "execution-expired",
                "expires_at": "2026-06-21T12:05:00+00:00",
                "base_snapshot_id": "snapshot-1",
            },
        ),
        _event("lease_expired", {"lease_id": "lease-expired", "node_id": "verifier-expired"}),
        _event(
            "node_state_changed",
            {
                "node_id": "verifier-expired",
                "new_state": "failed",
                "trigger": "lease_expired_without_callback",
                "reason": "lease_expired_without_callback",
            },
        ),
        _verification_report_accepted(
            node_id="verifier-pass",
            candidate_id="candidate-1",
            record_id="verification-pass",
            outcome="passed",
            value={
                "outcome": "passed",
                "grades": [{"requirement_id": "req-1", "grade": "A", "reason": "met"}],
            },
        ),
        _event(
            "verification_passed",
            {
                "verifier_node_id": "verifier-pass",
                "candidate_id": "candidate-1",
                "task_region_id": task_region_id("step-1", "task-1"),
                "record_id": "verification-pass",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "req-1", "grade": "A", "reason": "met"}],
                },
            },
        ),
        _verification_report_accepted(
            node_id="verifier-expired",
            candidate_id="candidate-1",
            record_id="verification-failed",
            outcome="failed",
            value={
                "outcome": "failed",
                "grades": [{"requirement_id": "req-2", "grade": "C", "reason": "not met"}],
            },
        ),
        _event(
            "verification_failed",
            {
                "verifier_node_id": "verifier-expired",
                "candidate_id": "candidate-1",
                "task_region_id": task_region_id("step-1", "task-1"),
                "record_id": "verification-failed",
                "value": {
                    "outcome": "failed",
                    "grades": [{"requirement_id": "req-2", "grade": "C", "reason": "not met"}],
                },
            },
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-accepted",
                "actor_role": "planner",
                "proposed_by_node_id": "planner-1",
            },
        ),
        _event(
            "graph_patch_rejected",
            {
                "patch_id": "patch-rejected",
                "actor_role": "planner",
                "proposed_by_node_id": "planner-1",
                "reason": "read_set_changed",
            },
        ),
        _event(
            "node_deferred",
            {"node_id": "review-final", "reason": "missing_required_input:verification_evidence"},
        ),
        _event(
            "command_rejected",
            {
                "command_type": "complete",
                "reason": "final invariant blockers remain",
                "blockers": [{"node_id": "review-final", "kind": "final_invariant"}],
            },
        ),
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/health")

    assert response.status_code == 200
    health = response.json()
    assert health["health_status"] == health["facts_status"] == "partial"
    assert health["counts"]["patches_accepted"] == 1
    assert health["counts"]["patches_rejected"] == 1
    assert health["counts"]["verifier_passed"] == 1
    assert health["counts"]["verifier_failed"] == 1
    assert health["counts"]["expired_leases"] is None
    assert health["counts"]["failed_nodes"] == 1
    assert "expired_leases" in health["unavailable_checks"]
    assert "failed_nodes" not in health["unavailable_checks"]
    assert health["failed_nodes"] == [
        {"node_id": "verifier-expired", "reason": "lease_expired_without_callback"}
    ]
    assert health["detail_meta"]["failed_nodes"] == {"total": 1, "truncated": False}
    assert health["expired_leases"] == []
    assert health["blockers"] == []
    assert health["verifier"] == {
        "passed": 1,
        "failed": 1,
        "recent": [
            {"node_id": "verifier-pass", "candidate_id": "candidate-1", "verdict": "passed"},
            {"node_id": "verifier-expired", "candidate_id": "candidate-1", "verdict": "failed"},
        ],
    }
    assert health["recent_patch_decisions"] == [
        {"patch_id": "patch-accepted", "decision": "accepted", "reason": None},
        {"patch_id": "patch-rejected", "decision": "rejected", "reason": "read_set_changed"},
    ]
    assert health["pending_gates"] == []
    assert health["review_blockers"] == []
    assert len(response.content) < 4_000


@pytest.mark.slow
async def test_graph_health_compacts_over_budget_candidate_identities(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    candidate_id = "candidate-" + ("x" * 1_000)
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-candidate-id-{uuid4().hex[:8]}"
    candidate_sha256 = sha256(candidate_id.encode()).hexdigest()
    compact_candidate_id = f"sha256:{candidate_sha256}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _verifier_node_created("verifier-1"),
                _verification_report_accepted(
                    node_id="verifier-1",
                    candidate_id=candidate_id,
                    record_id="verification-1",
                    outcome="passed",
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "verifier-1",
                        "candidate_id": candidate_id,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-1",
                    },
                ),
            ],
        )
        await session.commit()
        live_summary = (
            await session.execute(
                select(GraphEventSummaryModel.payload).where(
                    GraphEventSummaryModel.run_id == run_id,
                    GraphEventSummaryModel.event_type == "verification_passed",
                )
            )
        ).scalar_one()
        assert live_summary["candidate_id"] == compact_candidate_id
        assert live_summary["candidate_id_hashed"] is True
        assert live_summary["candidate_id_original_chars"] == len(candidate_id)
        assert live_summary["candidate_id_original_bytes"] == len(candidate_id.encode())
        assert live_summary["candidate_id_sha256"] == candidate_sha256
        assert candidate_id not in json.dumps(live_summary)

        await session.execute(
            delete(GraphEventSummaryModel).where(GraphEventSummaryModel.run_id == run_id)
        )
        await GraphEventStore(session).ensure_event_summaries(run_id)
        await session.commit()
        rebuilt_summary = (
            await session.execute(
                select(GraphEventSummaryModel.payload).where(
                    GraphEventSummaryModel.run_id == run_id,
                    GraphEventSummaryModel.event_type == "verification_passed",
                )
            )
        ).scalar_one()
        assert rebuilt_summary == live_summary

    response = await client.get(f"/api/runs/{run_id}/graph/health")

    assert response.status_code == 200
    assert response.json()["verifier"] == {
        "passed": 1,
        "failed": 0,
        "recent": [
            {
                "node_id": "verifier-1",
                "candidate_id": compact_candidate_id,
                "candidate_id_hashed": True,
                "candidate_id_original_chars": len(candidate_id),
                "candidate_id_original_bytes": len(candidate_id.encode()),
                "candidate_id_sha256": candidate_sha256,
                "verdict": "passed",
            }
        ],
    }
    assert candidate_id not in response.text


@pytest.mark.slow
async def test_graph_summary_event_preserves_compact_candidate_identity_metadata(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-summary-candidate-{uuid4().hex[:8]}"
    candidate_id = "candidate-" + ("候" * 1_000)
    candidate_sha256 = sha256(candidate_id.encode()).hexdigest()
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _verifier_node_created("verifier-1"),
                _verification_report_accepted(
                    node_id="verifier-1",
                    candidate_id=candidate_id,
                    record_id="verification-1",
                    outcome="passed",
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "verifier-1",
                        "candidate_id": candidate_id,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-1",
                    },
                ),
            ],
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=summary")

    assert response.status_code == 200
    payload = next(
        event["payload"]
        for event in response.json()
        if event["event_type"] == "verification_passed"
    )
    assert payload["candidate_id"] == f"sha256:{candidate_sha256}"
    assert payload["candidate_id_hashed"] is True
    assert payload["candidate_id_original_chars"] == len(candidate_id)
    assert payload["candidate_id_original_bytes"] == len(candidate_id.encode())
    assert payload["candidate_id_sha256"] == candidate_sha256
    assert candidate_id not in response.text


@pytest.mark.slow
async def test_graph_summary_event_keeps_persisted_depth_bounded_payload_opaque(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-summary-opaque-{uuid4().hex[:8]}"
    nested_evidence = {
        "level-1": {
            "level-2": {
                "level-3": {"entries": {f"entry-{index:02d}": index for index in range(33)}}
            }
        }
    }
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _verifier_node_created("verifier-opaque"),
                _verification_report_accepted(
                    node_id="verifier-opaque",
                    candidate_id="candidate-opaque",
                    record_id="verification-opaque",
                    outcome="passed",
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "verifier-opaque",
                        "candidate_id": "candidate-opaque",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-opaque",
                        "evidence": [nested_evidence],
                    },
                ),
            ],
        )
        await session.commit()
        persisted = (
            await session.execute(
                select(GraphEventSummaryModel.payload).where(
                    GraphEventSummaryModel.run_id == run_id,
                    GraphEventSummaryModel.event_type == "verification_passed",
                )
            )
        ).scalar_one()
    expected = {key: value for key, value in persisted.items() if key != "_graph_read_contract"}

    response = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=summary")

    assert response.status_code == 200
    payload = next(
        event["payload"]
        for event in response.json()
        if event["event_type"] == "verification_passed"
    )
    assert payload == expected


@pytest.mark.slow
async def test_graph_health_keeps_hashed_and_literal_candidate_identities_distinct(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-candidate-namespace-{uuid4().hex[:8]}"
    long_candidate_id = "candidate-" + ("x" * 1_000)
    candidate_sha256 = sha256(long_candidate_id.encode()).hexdigest()
    compact_candidate_id = f"sha256:{candidate_sha256}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _verifier_node_created("verifier-1"),
                _verification_report_accepted(
                    node_id="verifier-1",
                    candidate_id=long_candidate_id,
                    record_id="verification-long",
                    outcome="passed",
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "verifier-1",
                        "candidate_id": long_candidate_id,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-long",
                    },
                ),
                _verification_report_accepted(
                    node_id="verifier-1",
                    candidate_id=compact_candidate_id,
                    record_id="verification-literal",
                    outcome="failed",
                ),
                _event(
                    "verification_failed",
                    {
                        "verifier_node_id": "verifier-1",
                        "candidate_id": compact_candidate_id,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-literal",
                    },
                ),
            ],
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/health")

    assert response.status_code == 200
    health = response.json()
    assert health["counts"]["verifier_passed"] == 1
    assert health["counts"]["verifier_failed"] == 1
    assert health["verifier"] == {
        "passed": 1,
        "failed": 1,
        "recent": [
            {
                "node_id": "verifier-1",
                "candidate_id": compact_candidate_id,
                "candidate_id_hashed": True,
                "candidate_id_original_chars": len(long_candidate_id),
                "candidate_id_original_bytes": len(long_candidate_id.encode()),
                "candidate_id_sha256": candidate_sha256,
                "verdict": "passed",
            },
            {
                "node_id": "verifier-1",
                "candidate_id": compact_candidate_id,
                "verdict": "failed",
            },
        ],
    }


@pytest.mark.slow
async def test_graph_health_rejects_complete_legacy_summary_with_raw_over_budget_candidate(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-legacy-candidate-{uuid4().hex[:8]}"
    candidate_id = "candidate-" + ("x" * 1_000)
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _verifier_node_created("verifier-1"),
                _verification_report_accepted(
                    node_id="verifier-1",
                    candidate_id=candidate_id,
                    record_id="verification-1",
                    outcome="passed",
                ),
                _event(
                    "verification_passed",
                    {
                        "verifier_node_id": "verifier-1",
                        "candidate_id": candidate_id,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "verification-1",
                    },
                ),
            ],
        )
        await session.execute(
            update(GraphEventSummaryModel)
            .where(
                GraphEventSummaryModel.run_id == run_id,
                GraphEventSummaryModel.event_type == "verification_passed",
            )
            .values(
                payload={
                    "verifier_node_id": "verifier-1",
                    "candidate_id": candidate_id,
                    "task_region_id": task_region_id("step-1", "task-1"),
                    "record_id": "verification-1",
                }
            )
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/health")

    assert response.status_code == 200
    health = response.json()
    assert health["health_status"] == health["facts_status"] == "unavailable"
    assert health["counts"]["verifier_passed"] is None
    assert candidate_id not in response.text


@pytest.mark.slow
async def test_graph_health_reads_only_bounded_compact_details(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-health-bounded-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event("graph_patch_accepted", {"patch_id": f"patch-{index:03d}"})
                for index in range(25)
            ],
        )
        await session.commit()

    statements: list[str] = []

    def capture(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        statements.append(statement.lower())

    engine = app.state.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response = await client.get(f"/api/runs/{run_id}/graph/health")
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert response.status_code == 200
    health = response.json()
    assert health["counts"]["patches_accepted"] == 25
    assert len(health["recent_patch_decisions"]) == 20
    assert health["detail_meta"]["recent_patch_decisions"] == {"total": 25, "truncated": True}
    assert [row["patch_id"] for row in health["recent_patch_decisions"]] == [
        f"patch-{index:03d}" for index in range(5, 25)
    ]
    event_reads = [statement for statement in statements if "events_v2" in statement]
    assert event_reads
    assert all("payload" not in statement for statement in event_reads)
    snapshot_reads = [
        statement for statement in statements if "graph_projection_snapshots" in statement
    ]
    assert snapshot_reads
    assert all(
        "position" in statement and "node_states" not in statement for statement in snapshot_reads
    )
    assert not any("envelope" in statement for statement in statements)

    async with session_factory() as session:
        await session.execute(
            delete(GraphEventSummaryModel).where(GraphEventSummaryModel.run_id == run_id)
        )
        await session.commit()
    stale = await client.get(f"/api/runs/{run_id}/graph/health")
    assert stale.status_code == 200
    stale_health = stale.json()
    assert stale_health["health_status"] == stale_health["facts_status"] == "unavailable"
    assert stale_health["counts"]["patches_accepted"] is None
    assert "compact_event_summaries" in stale_health["unavailable_checks"]


@pytest.mark.slow
async def test_graph_projection_reflects_seeded_events(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-seeded-run"

    await _seed_graph_run(app, run_id)

    projection_resp = await client.get(f"/api/runs/{run_id}/graph")
    assert projection_resp.status_code == 200
    projection = projection_resp.json()
    assert projection["event_count"] > 0
    assert projection["run_state"] == "active"
    assert len(projection["node_states"]) > 0
    worker_node = next(
        node_id for node_id in projection["node_states"] if node_id.startswith("worker-")
    )

    events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")
    assert events_resp.status_code == 200
    all_events = events_resp.json()
    assert len(all_events) == projection["event_count"]

    filter_resp = await client.get(f"/api/runs/{run_id}/graph/events?from_position=2")
    assert filter_resp.status_code == 200
    filtered_events = filter_resp.json()
    assert len(filtered_events) <= len(all_events)
    assert all(event["position"] >= 2 for event in filtered_events)

    summary_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=summary")
    assert summary_resp.status_code == 200
    summary_events = summary_resp.json()
    assert len(summary_events) == len(all_events)
    root_summary = next(
        event for event in summary_events if event["payload"].get("node_id") == "root"
    )
    assert "routine" not in root_summary["payload"]

    invalid_summary_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=compact")
    assert invalid_summary_resp.status_code == 422

    detail_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{worker_node}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["state"] == projection["node_states"][worker_node]
    assert detail["node_id"] == worker_node

    not_found = await client.get(f"/api/runs/{run_id}/graph/nodes/nonexistent")
    assert not_found.status_code == 404


async def _finish_archival_maintenance(app: Any, run_id: str, *, batch_size: int = 37) -> int:
    """Resume archival work across fresh sessions, as an external maintainer does."""
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    attempts = 0
    complete = False
    while not complete:
        async with session_factory() as session:
            complete = await GraphEventStore(session).advance_archival_view_maintenance(
                run_id,
                batch_size=batch_size,
            )
            await session.commit()
        attempts += 1
        assert attempts < 100
    return attempts


@pytest.mark.slow
async def test_topology_and_regions_are_deprecated_without_contract_metadata_changes(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-deprecation-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)

    openapi = app.openapi()
    assert openapi["paths"]["/api/runs/{run_id}/graph/topology"]["get"]["deprecated"] is True
    assert openapi["paths"]["/api/runs/{run_id}/graph/regions"]["get"]["deprecated"] is True

    for route, collection in (("topology", "nodes"), ("regions", "regions")):
        response = await client.get(f"/api/runs/{run_id}/graph/{route}")
        assert response.status_code == 200
        assert response.headers["Deprecation"] == "true"
        assert "Sunset" not in response.headers
        assert "Link" not in response.headers
        assert response.json()[collection] == []


@pytest.mark.slow
async def test_archival_graph_views_page_over_cap_through_http(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Topology, blockers, and regions remain complete beyond one API page."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-pages-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    events = [
        _event(
            "node_created",
            {
                "node_id": f"check-{index:03d}",
                "kind": "check",
                "role": "check",
                "state": "planned",
                "task_region_id": f"region-{index:03d}",
            },
        )
        for index in range(101)
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

        checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
        assert checkpoint is not None
        assert checkpoint.target_position == 101

    stale = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert stale.status_code == 503
    assert stale.json()["detail"]["retryable"] is True
    insert_batch_sizes: list[int] = []

    def record_archival_insert_batch(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        executemany: bool,
    ) -> None:
        if not statement.lstrip().startswith(
            (
                "INSERT INTO graph_topology_view_entries",
                "INSERT INTO graph_final_blocker_view_entries",
                "INSERT INTO graph_region_view_entries",
            )
        ):
            return
        insert_batch_sizes.append(len(parameters) if executemany else 1)

    event.listen(
        app.state.engine.sync_engine, "before_cursor_execute", record_archival_insert_batch
    )
    try:
        assert await _finish_archival_maintenance(app, run_id, batch_size=37) == 1
    finally:
        event.remove(
            app.state.engine.sync_engine,
            "before_cursor_execute",
            record_archival_insert_batch,
        )
    assert len(insert_batch_sizes) > 3
    assert max(insert_batch_sizes) <= 37

    for path, collection in (
        ("topology", "nodes"),
        ("final-blockers", "blockers"),
        ("regions", "regions"),
    ):
        first = await client.get(f"/api/runs/{run_id}/graph/{path}")
        assert first.status_code == 200
        first_body = first.json()
        assert len(first.content) <= 262_144
        assert len(first_body[collection]) == 100
        assert first_body["truncated"] is True
        assert first_body["total_known"] > 100
        cursor = first_body["next_cursor"]
        assert cursor is not None

        received = len(first_body[collection])
        while cursor is not None:
            next_page = await client.get(f"/api/runs/{run_id}/graph/{path}?cursor={cursor}")
            assert next_page.status_code == 200
            next_body = next_page.json()
            assert len(next_page.content) <= 262_144
            assert next_body["total_known"] == first_body["total_known"]
            assert next_body[collection]
            received += len(next_body[collection])
            cursor = next_body["next_cursor"]
        assert received == first_body["total_known"]


@pytest.mark.slow
async def test_product_worker_publishes_coupled_archival_views(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """The production lifespan worker, not a GET, finishes staged view work."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-worker-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": f"worker-check-{index:03d}",
                        "kind": "check",
                        "role": "check",
                        "state": "planned",
                        "task_region_id": f"region-{index:03d}",
                    },
                )
                for index in range(101)
            ],
        )
        await session.commit()

    slices = 0
    while await advance_graph_archival_maintenance_once(app):
        slices += 1
        assert slices < 10

    response = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert response.status_code == 200
    anchor = response.json()["event_count"]
    for path in ("final-blockers", "regions"):
        sibling = await client.get(f"/api/runs/{run_id}/graph/{path}?expected_position={anchor}")
        assert sibling.status_code == 200
        assert sibling.json()["event_count"] == anchor


@pytest.mark.slow
async def test_archival_append_keeps_published_rows_while_dirty(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """An append marks stale without destroying the last complete generation."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-preserve-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            0,
            [_event("node_created", {"node_id": "node-1", "kind": "worker"})],
        )
        await session.commit()
    await _finish_archival_maintenance(app, run_id)

    async with session_factory() as session:
        before = int(
            await session.scalar(
                select(func.count())
                .select_from(GraphTopologyViewEntryModel)
                .where(GraphTopologyViewEntryModel.run_id == run_id)
            )
            or 0
        )
        await GraphEventStore(session).append_events(
            run_id,
            1,
            [_event("node_created", {"node_id": "node-2", "kind": "worker"})],
        )
        await session.commit()
        checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
        after = int(
            await session.scalar(
                select(func.count())
                .select_from(GraphTopologyViewEntryModel)
                .where(GraphTopologyViewEntryModel.run_id == run_id)
            )
            or 0
        )
    assert checkpoint is not None
    assert checkpoint.position == 1
    assert checkpoint.target_position == 2
    assert after == before
    unavailable = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert unavailable.status_code == 503

    await _finish_archival_maintenance(app, run_id)
    current = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert current.status_code == 200
    assert current.json()["event_count"] == 2


@pytest.mark.slow
async def test_archival_checkpoint_advances_by_projection_semantics(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Neutral usage advances a clean view; a real topology change does not."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-semantic-neutral-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            0,
            [_event("node_created", {"node_id": "worker-1", "kind": "worker"})],
        )
        await store.rebuild_archival_views(run_id)
        await session.commit()

    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            1,
            [
                _event(
                    "node_usage_recorded",
                    {
                        "node_id": "worker-1",
                        "node_kind": "worker",
                        "execution_id": "execution-1",
                        "usage_index": 0,
                        "usage_count": 1,
                        "usage_key": "execution-1:0",
                        "model": "test-model",
                        "gen_ai_usage_input_tokens": 2,
                        "gen_ai_usage_output_tokens": 3,
                    },
                )
            ],
        )
        await session.commit()
        checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
    assert checkpoint is not None
    assert checkpoint.position == 2
    assert checkpoint.target_position is None
    current = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert current.status_code == 200
    assert current.json()["event_count"] == 2

    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            2,
            [_event("node_created", {"node_id": "worker-2", "kind": "worker"})],
        )
        await session.commit()
        checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
    assert checkpoint is not None
    assert checkpoint.position == 2
    assert checkpoint.target_position == 3
    stale = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert stale.status_code == 503


@pytest.mark.slow
async def test_node_collection_prefix_publishes_without_worker_state(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Large node owners publish directly from bounded normalized facts."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-node-maintenance-{uuid4().hex[:8]}"
    node_id = "worker-1"
    await _save_manual_graph_run(app, run_id)
    events = [
        _event(
            "node_created",
            {"node_id": node_id, "kind": "worker", "state": "planned"},
        ),
        *[
            _event(
                "node_state_changed",
                {"node_id": node_id, "new_state": "planned"},
            )
            for _ in range(600)
        ],
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    current = await client.get(f"/api/runs/{run_id}/graph/nodes/{node_id}")
    assert current.status_code == 200
    body = current.json()
    event_meta = body["collection_meta"]["events"]
    assert event_meta["total_known"] == 601
    assert event_meta["truncated"] is True
    assert event_meta["original_bytes"] is None
    assert event_meta["sha256"] is None


@pytest.mark.slow
async def test_archival_graph_views_honor_expected_position_through_http(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A client can reject a mixed multi-view assembly after the graph advances."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-expected-position-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": "check-1",
                        "kind": "check",
                        "role": "check",
                        "state": "planned",
                        "task_region_id": "region-1",
                    },
                )
            ],
        )
        await session.commit()

    await _finish_archival_maintenance(app, run_id)

    for path in ("topology", "final-blockers", "regions"):
        response = await client.get(f"/api/runs/{run_id}/graph/{path}?expected_position=1")
        assert response.status_code == 200
        assert response.json()["event_count"] == 1

    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            1,
            [_event("node_state_changed", {"node_id": "check-1", "new_state": "completed"})],
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/topology?expected_position=1")
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "expected_position_mismatch",
        "run_id": run_id,
        "expected_position": 1,
        "current_position": 2,
        "retryable": True,
    }


@pytest.mark.slow
async def test_archival_graph_views_byte_pack_oversized_entries_through_http(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A page chooses rows before decoding payloads and surfaces nested truncation."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-byte-pack-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    events = [
        _event(
            "node_created",
            {
                "node_id": f"check-{index:03d}-" + ("x" * 4_000),
                "kind": "check",
                "role": "check",
                "state": "planned",
                "task_region_id": "one-region",
            },
        )
        for index in range(101)
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    stale = await client.get(f"/api/runs/{run_id}/graph/regions")
    assert stale.status_code == 503
    await _finish_archival_maintenance(app, run_id)

    topology = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert topology.status_code == 200
    assert len(topology.content) <= 262_144
    topology_body = topology.json()
    assert topology_body["partial"] is False
    assert topology_body["collection_meta"] == {}
    assert 0 < len(topology_body["nodes"]) < 100
    assert topology_body["truncated"] is True

    regions = await client.get(f"/api/runs/{run_id}/graph/regions")
    assert regions.status_code == 200
    assert len(regions.content) <= 262_144
    region_body = regions.json()
    assert len(region_body["regions"]) == 1
    assert len(region_body["regions"][0]["blockers"]) <= 100


@pytest.mark.slow
async def test_archival_nested_collections_are_truthfully_bounded_through_http(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Topology bindings, blocker support, and region prefixes expose exact caps."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-nested-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    record_ids = [f"candidate-{index:04d}" for index in range(251)]
    events = [
        _event(
            "node_created",
            {
                "node_id": "producer",
                "kind": "worker",
                "state": "completed",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "consumer",
                "kind": "verifier",
                "state": "completed",
            },
        ),
        _event(
            "edge_created",
            {
                "edge_id": "large-binding",
                "from_node_id": "producer",
                "from_port": "candidate",
                "to_node_id": "consumer",
                "to_port": "candidate_under_test",
                "required": True,
                "dependency_type": "input_binding",
                "binding_policy": "bind_all",
            },
        ),
        *[
            _event(
                "output_record_accepted",
                {
                    "record_id": record_id,
                    "record_kind": "output",
                    "record_type": "candidate",
                    "producer_node_id": "producer",
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "candidate_id": record_id,
                    "value": {"summary": record_id},
                },
            )
            for record_id in record_ids
        ],
        _event(
            "input_bound",
            {
                "edge_id": "large-binding",
                "to_node_id": "consumer",
                "to_port": "candidate_under_test",
                "record_ids": record_ids,
                "bound_at_position": 0,
                "binding_policy": "bind_all",
            },
        ),
        *[
            _event(
                "node_created",
                {
                    "node_id": f"check-{index:03d}",
                    "kind": "check",
                    "role": "check",
                    "state": "planned",
                    "task_region_id": "one-region",
                },
            )
            for index in range(101)
        ],
        _event(
            "requirement_revision_recorded",
            {
                "requirement_id": "R-large",
                "version_id": "R-large.v1",
                "classification": "initial",
            },
        ),
        *[
            _event(
                "support_evidence_recorded",
                {
                    "support_id": f"support-{index:04d}",
                    "evidence_id": f"evidence-{index:04d}",
                    "requirement_id": "R-large",
                    "requirement_version_id": "R-large.v1",
                    "status": "active",
                },
            )
            for index in range(251)
        ],
        _event(
            "requirement_revision_recorded",
            {
                "requirement_id": "R-large",
                "version_id": "R-large.v2",
                "classification": "semantic",
                "previous_version_id": "R-large.v1",
            },
        ),
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()
    await _finish_archival_maintenance(app, run_id, batch_size=17)

    async def all_pages(path: str, collection: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        items: list[dict[str, Any]] = []
        metadata: dict[str, Any] = {}
        cursor: str | int | None = 0
        while cursor is not None:
            response = await client.get(f"/api/runs/{run_id}/graph/{path}?limit=23&cursor={cursor}")
            assert response.status_code == 200
            assert len(response.content) <= 262_144
            body = response.json()
            items.extend(body[collection])
            metadata.update(body["collection_meta"])
            cursor = body["next_cursor"]
        return items, metadata

    topology_items, topology_meta = await all_pages("topology", "edges")
    edge_payload = next(item for item in topology_items if item["edge_id"] == "large-binding")
    assert len(edge_payload["binding"]["record_ids"]) == 50
    assert len(edge_payload["bound_records"]) == 50
    record_ids_meta = topology_meta["large-binding:$.binding.record_ids"]
    bound_records_meta = topology_meta["large-binding:$.bound_records"]
    assert record_ids_meta["total_known"] == 251
    assert record_ids_meta["next_cursor"] == "candidate-0049"
    assert record_ids_meta["original_bytes"] is None
    assert record_ids_meta["sha256"] is None
    assert bound_records_meta["total_known"] == 251
    assert bound_records_meta["next_cursor"] == "candidate-0049"
    assert bound_records_meta["original_bytes"] is None
    assert bound_records_meta["sha256"] is None

    blockers, blocker_meta = await all_pages("final-blockers", "blockers")
    stale = next(item for item in blockers if item["kind"] == "stale_support_evidence")
    assert len(stale["support_ids"]) == 50
    support_meta = blocker_meta["R-large:$.support_ids"]
    assert support_meta["total_known"] == 251
    assert support_meta["next_cursor"] == "support-0049"
    assert support_meta["original_bytes"] is None
    assert support_meta["sha256"] is None

    regions = await client.get(f"/api/runs/{run_id}/graph/regions")
    assert regions.status_code == 200
    region_body = regions.json()
    region = next(item for item in region_body["regions"] if item["task_region_id"] == "one-region")
    assert len(region["blockers"]) == 50
    region_meta = region_body["collection_meta"]["one-region:$.blockers"]
    assert region_meta["total_known"] == 102
    assert region_meta["next_cursor"] == 50

    first_generation = {
        "topology": (topology_items, topology_meta),
        "final-blockers": (blockers, blocker_meta),
        "regions": region_body,
    }
    async with session_factory() as session:
        await GraphEventStore(session).rebuild_read_models(run_id, batch_size=31)
        await session.commit()
    stale = await client.get(f"/api/runs/{run_id}/graph/final-blockers")
    assert stale.status_code == 503
    await _finish_archival_maintenance(app, run_id, batch_size=29)
    rebuilt_topology = await all_pages("topology", "edges")
    rebuilt_blockers = await all_pages("final-blockers", "blockers")
    rebuilt_regions_response = await client.get(f"/api/runs/{run_id}/graph/regions")
    assert rebuilt_regions_response.status_code == 200
    assert {
        "topology": rebuilt_topology,
        "final-blockers": rebuilt_blockers,
        "regions": rebuilt_regions_response.json(),
    } == first_generation


@pytest.mark.slow
async def test_archival_read_rejects_falsified_oversized_json_before_decode(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-corrupt-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [_event("node_created", {"node_id": "node-1", "kind": "worker"})],
        )
        await session.commit()
    await _finish_archival_maintenance(app, run_id)

    async with session_factory() as session:
        await session.execute(
            update(GraphTopologyViewEntryModel)
            .where(GraphTopologyViewEntryModel.run_id == run_id)
            .values(payload={"node_id": "x" * 300_000}, payload_bytes=1)
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "entry_exceeds_byte_cap"


@pytest.mark.slow
async def test_archival_generation_failure_rolls_back_all_three_owners(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A failed replacement preserves old rows and leaves every route retryable."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-rollback-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": "check-1",
                        "kind": "check",
                        "state": "planned",
                        "task_region_id": "region-1",
                    },
                )
            ],
        )
        await session.commit()
    await _finish_archival_maintenance(app, run_id)

    async with session_factory() as session:
        old_count_values: list[int] = []
        for model in (
            GraphTopologyViewEntryModel,
            GraphFinalBlockerViewEntryModel,
            GraphRegionViewEntryModel,
        ):
            old_count_values.append(
                int(
                    await session.scalar(
                        select(func.count()).select_from(model).where(model.run_id == run_id)
                    )
                    or 0
                )
            )
        old_counts = tuple(old_count_values)
        await GraphEventStore(session).append_events(
            run_id,
            1,
            [_event("node_created", {"node_id": "node-2", "kind": "worker"})],
        )
        await session.commit()

    def fail_replacement_insert(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().startswith("INSERT INTO graph_topology_view_entries"):
            raise RuntimeError("injected archival replacement failure")

    event.listen(app.state.engine.sync_engine, "before_cursor_execute", fail_replacement_insert)
    try:
        async with session_factory() as session:
            with pytest.raises(RuntimeError, match="injected archival replacement failure"):
                await GraphEventStore(session).rebuild_archival_views(run_id, batch_size=1)
            await session.commit()
    finally:
        event.remove(
            app.state.engine.sync_engine,
            "before_cursor_execute",
            fail_replacement_insert,
        )

    async with session_factory() as session:
        count_values: list[int] = []
        for model in (
            GraphTopologyViewEntryModel,
            GraphFinalBlockerViewEntryModel,
            GraphRegionViewEntryModel,
        ):
            count_values.append(
                int(
                    await session.scalar(
                        select(func.count()).select_from(model).where(model.run_id == run_id)
                    )
                    or 0
                )
            )
        counts = tuple(count_values)
        checkpoint = await session.get(GraphArchivalViewCheckpointModel, run_id)
    assert counts == old_counts
    assert checkpoint is not None
    assert checkpoint.position == 1
    assert checkpoint.target_position == 2
    for path in ("topology", "final-blockers", "regions"):
        response = await client.get(f"/api/runs/{run_id}/graph/{path}")
        assert response.status_code == 503
        assert response.json()["detail"]["retryable"] is True


@pytest.mark.slow
async def test_archival_all_page_http_bodies_match_delete_and_rebuild(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Every public archival page is identical after explicit maintenance rebuild."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-archival-rebuild-parity-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": f"check-{index:03d}",
                        "kind": "check",
                        "role": "check",
                        "state": "planned",
                        "task_region_id": "one-region",
                    },
                )
                for index in range(151)
            ],
        )
        await session.commit()
    await _finish_archival_maintenance(app, run_id, batch_size=19)

    async def all_pages(path: str) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        cursor: str | int | None = 0
        while cursor is not None:
            response = await client.get(f"/api/runs/{run_id}/graph/{path}?limit=23&cursor={cursor}")
            assert response.status_code == 200
            assert len(response.content) <= 262_144
            body = response.json()
            pages.append(body)
            cursor = body["next_cursor"]
        return pages

    live = {path: await all_pages(path) for path in ("topology", "final-blockers", "regions")}
    async with session_factory() as session:
        store = GraphEventStore(session)
        await store.rebuild_read_models(run_id, batch_size=17)
        await session.commit()
    stale = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert stale.status_code == 503
    await _finish_archival_maintenance(app, run_id, batch_size=19)
    rebuilt = {path: await all_pages(path) for path in ("topology", "final-blockers", "regions")}
    assert rebuilt == live


@pytest.mark.slow
async def test_graph_final_blockers_surface_failed_outbox_rows(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-failed-outbox-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id, 0, [_event("run_lifecycle_changed", {"to_state": "active"})]
        )
        await GraphEventStore(session).rebuild_archival_views(run_id)
        await session.commit()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            session.add(
                GraphOutboxModel(
                    event_id="failed-outbox-event",
                    run_id=run_id,
                    kind="agent_dispatch",
                    payload={"event_id": "failed-outbox-event", "node_id": "worker-1"},
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                    next_attempt_at=None,
                    last_error=None,
                )
            )

    dispatcher = OutboxDispatcher(
        session_factory,
        _AlwaysFailingOutboxExecutor(),
        FakeClock(),
        retry_base_seconds=0,
        retry_factor=1,
        retry_jitter_seconds=0,
    )
    assert await dispatcher.dispatch_pending(run_id=run_id) == []

    async with session_factory() as session:
        failed_row = (
            await session.execute(
                select(GraphOutboxModel).where(GraphOutboxModel.event_id == "failed-outbox-event")
            )
        ).scalar_one()
    assert failed_row.status == "failed"
    assert failed_row.attempts == 3
    assert failed_row.last_error == "agent dispatch exploded"

    response = await client.get(f"/api/runs/{run_id}/graph/final-blockers")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] == run_id
    blocker = next(
        item
        for item in body["blockers"]
        if item["kind"] == "failed_outbox_row" and item["outbox_event_id"] == "failed-outbox-event"
    )
    assert blocker["reason"] == (
        f"outbox row failed for run {run_id}: agent_dispatch: agent dispatch exploded"
    )
    assert blocker["state"] == "failed"
    assert blocker["support_ids"] == ["failed-outbox-event"]
    assert blocker["run_id"] == run_id
    assert isinstance(blocker["outbox_id"], int)
    assert blocker["outbox_kind"] == "agent_dispatch"
    assert blocker["outbox_last_error"] == "agent dispatch exploded"

    assert blocker["outbox_attempts"] == 3


@pytest.mark.slow
async def test_graph_final_blocker_outbox_cursor_keeps_the_boundary_row(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-failed-outbox-pages-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id, 0, [_event("run_lifecycle_changed", {"to_state": "active"})]
        )
        await GraphEventStore(session).rebuild_archival_views(run_id)
        await session.commit()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    GraphOutboxModel(
                        event_id=f"failed-outbox-{index:03d}",
                        run_id=run_id,
                        kind="agent_dispatch",
                        payload={"event_id": f"failed-outbox-{index:03d}"},
                        status="failed",
                        attempts=1,
                        created_at=now,
                        updated_at=now,
                        next_attempt_at=None,
                        last_error="failed",
                    )
                    for index in range(101)
                ]
            )

    first = await client.get(f"/api/runs/{run_id}/graph/final-blockers")
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert len(first_body["blockers"]) == 100
    cursor = first_body["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("outbox:")

    second = await client.get(f"/api/runs/{run_id}/graph/final-blockers?cursor={cursor}")
    assert second.status_code == 200
    second_body = second.json()
    assert [blocker["outbox_event_id"] for blocker in second_body["blockers"]] == [
        "failed-outbox-100"
    ]
    assert second_body["next_cursor"] is None


@pytest.mark.slow
async def test_graph_final_blockers_all_pages_do_not_repeat_outbox_overlay(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """The archival and failed-outbox cursor namespaces join exactly once."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-final-blocker-all-pages-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": f"check-{index:03d}",
                        "kind": "check",
                        "role": "check",
                        "state": "planned",
                        "task_region_id": "region-1",
                    },
                )
                for index in range(101)
            ],
        )
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        session.add_all(
            [
                GraphOutboxModel(
                    event_id=f"failed-overlay-{index:03d}",
                    run_id=run_id,
                    kind="agent_dispatch",
                    payload={"event_id": f"failed-overlay-{index:03d}"},
                    status="failed",
                    attempts=1,
                    created_at=now,
                    updated_at=now,
                    next_attempt_at=None,
                    last_error="failed",
                )
                for index in range(101)
            ]
        )
        await session.commit()
    await _finish_archival_maintenance(app, run_id)

    cursor: str | int | None = 0
    identities: list[tuple[str, str | int]] = []
    total_known: int | None = None
    while cursor is not None:
        response = await client.get(
            f"/api/runs/{run_id}/graph/final-blockers?cursor={cursor}&limit=37"
        )
        assert response.status_code == 200
        assert len(response.content) <= 262_144
        body = response.json()
        total_known = body["total_known"] if total_known is None else total_known
        assert body["total_known"] == total_known
        for blocker in body["blockers"]:
            if blocker["kind"] == "failed_outbox_row":
                identities.append(("outbox", blocker["outbox_id"]))
            else:
                identities.append(("archival", json.dumps(blocker, sort_keys=True)))
        cursor = body["next_cursor"]

    assert len(identities) == total_known
    assert len(identities) == len(set(identities))
    assert sum(kind == "outbox" for kind, _ in identities) == 101


@pytest.mark.slow
async def test_graph_final_blockers_bound_failed_outbox_overlay_through_http(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A failed side effect cannot bypass final-blocker byte/partial contracts."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-failed-outbox-bounded-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id, 0, [_event("run_lifecycle_changed", {"to_state": "active"})]
        )
        await GraphEventStore(session).rebuild_archival_views(run_id)
        await session.commit()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    GraphOutboxModel(
                        event_id=f"failed-outbox-bounded-{index:03d}",
                        run_id=run_id,
                        kind="agent_dispatch",
                        # This opaque JSON must not be selected by the route.
                        payload={"opaque": "z" * 80_000},
                        status="failed",
                        attempts=1,
                        created_at=now,
                        updated_at=now,
                        next_attempt_at=None,
                        last_error="x" * 16_000,
                    )
                    for index in range(101)
                ]
            )

    first = await client.get(f"/api/runs/{run_id}/graph/final-blockers")
    assert first.status_code == 200, first.text
    assert len(first.content) <= 262_144
    body = first.json()
    assert body["partial"] is True
    assert len(body["blockers"]) == 100
    assert body["next_cursor"].startswith("outbox:")
    first_blocker = body["blockers"][0]
    assert first_blocker["outbox_last_error"].startswith("sha256:")
    meta = body["collection_meta"][f"outbox:{first_blocker['outbox_id']}:$.outbox_last_error"]
    assert meta["truncated"] is True
    assert meta["original_bytes"] == 16_000
    assert len(meta["sha256"]) == 64

    second = await client.get(
        f"/api/runs/{run_id}/graph/final-blockers?cursor={body['next_cursor']}"
    )
    assert second.status_code == 200
    assert len(second.content) <= 262_144
    assert len(second.json()["blockers"]) == 1
    assert second.json()["next_cursor"] is None


@pytest.mark.slow
async def test_operator_graph_patch_endpoint_accepts_human_patch(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-operator-patch-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [_event("run_lifecycle_changed", {"to_state": "active"})],
        )
        await session.commit()

    response = await client.post(
        f"/api/runs/{run_id}/graph/patch",
        json={
            "patch_id": "operator-patch-1",
            "ops": [
                {
                    "op": "create_node",
                    "node": {"node_id": "operator-note", "kind": "artifact"},
                }
            ],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run_id
    assert body["accepted"] is True
    assert any(event["event_type"] == "graph_patch_accepted" for event in body["events"])
    assert any(
        event["event_type"] == "node_created" and event["payload"]["node_id"] == "operator-note"
        for event in body["events"]
    )


@pytest.mark.slow
async def test_operator_graph_patch_generates_id_only_when_patch_id_is_omitted(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-operator-patch-generated-id-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [_event("run_lifecycle_changed", {"to_state": "active"})],
        )
        await session.commit()

    response = await client.post(
        f"/api/runs/{run_id}/graph/patch",
        json={"ops": []},
    )

    assert response.status_code == 200
    assert response.json()["patch_id"].startswith("operator-patch-")


@pytest.mark.slow
async def test_operator_graph_patch_rejects_noncanonical_payload_fields(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    payload = {"patch_id": "p", "base_graph_position": "0", "ops": []}
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-operator-patch-invalid-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [_event("run_lifecycle_changed", {"to_state": "active"})],
        )
        await session.commit()

    response = await client.post(f"/api/runs/{run_id}/graph/patch", json=payload)

    assert response.status_code == 422


@pytest.mark.slow
async def test_graph_projection_ignores_stale_paused_workflow_row(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-paused-effective-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        stored = await session.get(RunModel, run_id)
        assert stored is not None
        stored.status = RunStatus.PAUSED
        stored.pause_reason = "graph_blocked"
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph")
    assert response.status_code == 200
    projection = response.json()
    assert projection["event_count"] > 0
    assert projection["run_state"] == "active"
    detail = await client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "active"
    assert detail.json()["pause_reason"] is None


@pytest.mark.slow
async def test_graph_projection_uses_current_snapshot_task_states(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-fresh-task-states-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        snapshot = await GraphEventStore(session).read_projection_snapshot(run_id)
        assert snapshot is not None
        snapshot.task_states = {"task-1": "snapshot-value"}
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph")
    assert response.status_code == 200
    projection = response.json()
    assert projection["task_states"] == {"task-1": "snapshot-value"}


@pytest.mark.slow
async def test_graph_projection_uses_snapshot_without_replaying_large_history(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-snapshot-read-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        history = [_event("run_lifecycle_changed", {"to_state": "active"}) for _ in range(1_000)]
        await store.append_events(run_id, position, history)
        snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert snapshot is not None
        expected_task_states = {"task-z": "blocked", "task-a": "ready"}
        snapshot.task_states = expected_task_states
        await session.commit()

    statements: list[str] = []

    def capture_statements(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        normalized = statement.lower()
        if "events_v2" in normalized and "select" in normalized:
            statements.append(normalized)

    engine = app.state.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture_statements)
    try:
        response = await client.get(f"/api/runs/{run_id}/graph")
    finally:
        event.remove(engine, "before_cursor_execute", capture_statements)

    assert response.status_code == 200
    body = response.json()
    assert body["task_states"] == expected_task_states
    assert list(body["task_states"]) == list(expected_task_states)
    assert statements
    assert all("max(" in statement for statement in statements)
    assert not any("json_extract" in statement for statement in statements)
    assert not any("order by" in statement for statement in statements)

    empty_run_id = f"graph-empty-read-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, empty_run_id)
    empty_response = await client.get(f"/api/runs/{empty_run_id}/graph")
    assert empty_response.status_code == 200
    assert empty_response.json()["task_states"] == {}


async def _seed_rebuilt_human_gate_read_models(
    app: Any,
    run_id: str,
    *,
    count: int,
    aggregate_pressure: bool = False,
    options: list[str] | None = None,
) -> None:
    await _save_manual_graph_run(app, run_id)
    events = []
    for index in reversed(range(count)):
        payload: dict[str, Any] = {
            "node_id": f"gate-{index:03d}",
            "kind": "human_gate",
            "role": "approval",
            "state": "blocked",
            "gate_type": "human_approval",
            "prompt": (
                f"prompt-{index:03d}-" + ("p" * 4_080) if aggregate_pressure else f"Approve {index}"
            ),
            "blocker": (
                f"blocker-{index:03d}-" + ("b" * 4_080) if aggregate_pressure else "human approval"
            ),
        }
        if aggregate_pressure or (options is not None and index == 0):
            payload["decision_request"] = {
                "decision_type": "approval",
                "options": options if options is not None and index == 0 else ["approve"],
                "default_option": "option-000" if options is not None and index == 0 else "approve",
                "consequence_summary": (
                    f"consequence-{index:03d}-" + ("c" * 4_075)
                    if aggregate_pressure
                    else "Choose one option."
                ),
            }
        events.append(_event("node_created", payload))

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        graph_store = GraphEventStore(session)
        await graph_store.append_events(run_id, 0, events)
        await graph_store.delete_read_models(run_id)
        await graph_store.rebuild_read_models(run_id)
        await session.commit()


@pytest.mark.slow
async def test_decision_route_cursor_uses_aggregate_pressure_field_prefix(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-gate-pressure-cursor-{uuid4().hex[:8]}"
    await _seed_rebuilt_human_gate_read_models(
        app,
        run_id,
        count=60,
        aggregate_pressure=True,
    )

    response = await client.get(f"/api/runs/{run_id}/graph/decisions")

    assert response.status_code == 200
    body = response.json()
    assert [gate["node_id"] for gate in body["pending_gates"]] == [
        f"gate-{index:03d}" for index in range(30)
    ]
    assert body["truncated"] is True
    assert body["next_cursor"] == "gate-029"
    decisions_meta = body["collection_meta"]["decisions"]
    assert decisions_meta["next_cursor"] == "gate-029"
    assert decisions_meta["fields"]["pending_gates"]["next_cursor"] == "gate-029"


@pytest.mark.slow
async def test_gate_routes_use_count_capped_field_prefix_cursors(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-gate-count-cursor-{uuid4().hex[:8]}"
    await _seed_rebuilt_human_gate_read_models(app, run_id, count=101)

    scheduler_response = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    decision_response = await client.get(f"/api/runs/{run_id}/graph/decisions")

    assert scheduler_response.status_code == 200
    scheduler = scheduler_response.json()
    assert len(scheduler["scheduler"]["blocked"]) == 100
    assert scheduler["next_cursor"] == "gate-099"
    scheduler_meta = scheduler["collection_meta"]["scheduler"]
    assert scheduler_meta["next_cursor"] == "gate-099"
    assert scheduler_meta["fields"]["blocked"]["next_cursor"] == "gate-099"

    assert decision_response.status_code == 200
    decisions = decision_response.json()
    assert len(decisions["pending_gates"]) == 100
    assert decisions["next_cursor"] == "gate-099"
    decisions_meta = decisions["collection_meta"]["decisions"]
    assert decisions_meta["next_cursor"] == "gate-099"
    assert decisions_meta["fields"]["pending_gates"]["next_cursor"] == "gate-099"


@pytest.mark.slow
async def test_decision_route_attributes_nested_options_metadata_to_gate_identity(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-gate-options-cursor-{uuid4().hex[:8]}"
    await _seed_rebuilt_human_gate_read_models(
        app,
        run_id,
        count=1,
        options=[f"option-{index:03d}" for index in reversed(range(51))],
    )

    response = await client.get(f"/api/runs/{run_id}/graph/decisions")

    assert response.status_code == 200
    body = response.json()
    assert body["pending_gates"][0]["options"] == [f"option-{index:03d}" for index in range(50)]
    assert body["next_cursor"] == "option-049"
    options_meta = body["collection_meta"]["decisions"]["fields"]["pending_gates.gate-000.options"]
    assert options_meta["owner"] == "decisions.pending_gates.gate-000.options"
    assert options_meta["total_known"] == 51
    assert options_meta["next_cursor"] == "option-049"


@pytest.mark.slow
async def test_active_graph_execution_readback_uses_bounded_summary_paths(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-active-readback"

    await _seed_graph_run(app, run_id)

    projection_resp = await client.get(f"/api/runs/{run_id}/graph")
    assert projection_resp.status_code == 200
    projection = projection_resp.json()
    active_leases = [
        lease for lease in projection["leases"].values() if lease.get("state") == "active"
    ]
    assert active_leases
    active_node_id = active_leases[0]["node_id"]

    scheduler_resp = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=summary")
    node_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{active_node_id}")

    assert scheduler_resp.status_code == 200
    assert events_resp.status_code == 200
    assert node_resp.status_code == 200

    scheduler = scheduler_resp.json()
    assert any(lease["node_id"] == active_node_id for lease in scheduler["leases"]["active"])

    summary_events = events_resp.json()
    assert len(summary_events) == projection["event_count"]
    assert all("routine" not in event["payload"] for event in summary_events)

    node = node_resp.json()
    assert node["node_id"] == active_node_id
    assert node["active_lease"]["state"] == "active"
    assert all("routine" not in event["payload"] for event in node["events"])


@pytest.mark.slow
async def test_graph_projection_routes_report_deleted_read_models_unavailable(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-read-model-api-rebuild"
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        current_position = await GraphEventStore(session).current_position(run_id)
        await session.execute(
            delete(GraphEventSummaryModel).where(GraphEventSummaryModel.run_id == run_id)
        )
        await session.execute(
            delete(GraphProjectionSnapshotModel).where(
                GraphProjectionSnapshotModel.run_id == run_id
            )
        )
        await session.commit()

    scheduler_resp = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    decisions_resp = await client.get(f"/api/runs/{run_id}/graph/decisions")
    projection_resp = await client.get(f"/api/runs/{run_id}/graph")
    summary_events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=summary")

    for response, read_model in (
        (scheduler_resp, "graph_projection_snapshot"),
        (decisions_resp, "graph_projection_snapshot"),
        (projection_resp, "graph_projection_snapshot"),
        (summary_events_resp, "graph_event_summaries"),
    ):
        assert response.status_code == 503
        assert response.json()["detail"] == {
            "code": "read_model_unavailable",
            "run_id": run_id,
            "read_model": read_model,
            "current_position": current_position,
            "reason": "missing_or_stale",
            "retryable": True,
        }

    async with session_factory() as session:
        assert await session.get(GraphProjectionSnapshotModel, run_id) is None
        count = await session.scalar(
            select(func.count())
            .select_from(GraphEventSummaryModel)
            .where(GraphEventSummaryModel.run_id == run_id)
        )
        assert count == 0


@pytest.mark.graph_qualification
async def test_node_detail_reports_no_active_lease_after_release(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-node-detail-released-lease"
    await _seed_worker_verifier_cycle(app, run_id)

    graph_response = await client.get(f"/api/runs/{run_id}/graph")
    assert graph_response.status_code == 200
    leases = graph_response.json()["leases"]
    released = next(lease for lease in leases.values() if lease["state"] == "released")
    node_id = released["node_id"]
    for payload_mode in ("summary", "full"):
        response = await client.get(
            f"/api/runs/{run_id}/graph/nodes/{node_id}?payload_mode={payload_mode}"
        )
        assert response.status_code == 200
        assert response.json()["active_lease"] is None
    assert leases[released["lease_id"]]["state"] == "released"

    # A retained read-model row can still contain the old inactive selection.
    # The API must correct it without rewriting canonical history.
    async with app.state.session_factory() as session:
        row = await session.get(GraphNodeDetailSummaryModel, (run_id, node_id))
        assert row is not None
        row.active_lease = released
        await session.commit()
    for payload_mode in ("summary", "full"):
        response = await client.get(
            f"/api/runs/{run_id}/graph/nodes/{node_id}?payload_mode={payload_mode}"
        )
        assert response.status_code == 200
        assert response.json()["active_lease"] is None


@pytest.mark.slow
async def test_node_detail_returns_inputs_outputs_filestate_callbacks(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-node-detail-cycle"
    await _seed_worker_verifier_cycle(app, run_id)

    events_resp = await client.get(f"/api/runs/{run_id}/graph/events")
    assert events_resp.status_code == 200
    events = events_resp.json()
    worker_node = next(
        event["payload"]["node_id"]
        for event in events
        if event["event_type"] == "node_created" and event["payload"].get("kind") == "worker"
    )
    verifier_node = next(
        event["payload"]["node_id"]
        for event in events
        if event["event_type"] == "node_created" and event["payload"].get("kind") == "verifier"
    )

    summary_worker_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{worker_node}")
    assert summary_worker_resp.status_code == 200
    summary_worker = summary_worker_resp.json()
    assert summary_worker["kind"] == "worker"
    assert summary_worker["output_records"]
    assert summary_worker["output_records"][0]["record_id"]
    assert summary_worker["output_records"][0]["port"]
    assert "value" not in summary_worker["output_records"][0]
    assert summary_worker["file_state_records"]
    assert summary_worker["file_state_records"][0]["classification_summary"]["total_paths"] == 0
    assert summary_worker["snapshot_authority"]["accepted_snapshot"]["snapshot_id"] == (
        f"snapshot-{worker_node}"
    )

    summary_verifier_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{verifier_node}")
    assert summary_verifier_resp.status_code == 200
    summary_verifier = summary_verifier_resp.json()
    assert summary_verifier["input_ports"]["candidate_under_test"] == [
        summary_worker["output_records"][0]["record_id"]
    ]
    assert summary_verifier["snapshot_authority"] == summary_worker["snapshot_authority"]

    worker_resp = await client.get(
        f"/api/runs/{run_id}/graph/nodes/{worker_node}?payload_mode=full"
    )
    assert worker_resp.status_code == 200
    worker = worker_resp.json()
    assert worker["kind"] == "worker"
    assert worker["role"] == "builder"
    assert worker["output_records"]
    assert any(record["record_kind"] == "output" for record in worker["output_records"])
    assert worker["file_state_records"]
    file_state = worker["file_state_records"][0]
    assert file_state["verdict"] == "captured"
    assert file_state["classification_summary"]["total_paths"] == 2
    assert file_state["classification_summary"]["classifications"]["test_artifact"] == 1
    assert worker["active_lease"] is None
    worker_callback_types = [event["event_type"] for event in worker["callback_history"]]
    assert worker_callback_types == ["node_state_changed", "callback_accepted"]
    assert [event["position"] for event in worker["callback_history"]] == sorted(
        event["position"] for event in worker["callback_history"]
    )

    verifier_resp = await client.get(
        f"/api/runs/{run_id}/graph/nodes/{verifier_node}?payload_mode=full"
    )
    assert verifier_resp.status_code == 200
    verifier = verifier_resp.json()
    assert verifier["kind"] == "verifier"
    assert verifier["input_ports"]["candidate_under_test"] == [
        worker["output_records"][0]["record_id"]
    ]
    assert verifier["output_records"]
    assert verifier["output_records"][0]["record_kind"] == "verification"
    verifier_callback_types = [event["event_type"] for event in verifier["callback_history"]]
    assert verifier_callback_types == ["node_state_changed", "callback_accepted"]


@pytest.mark.slow
async def test_full_node_detail_hydrates_only_target_node_event_rows(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-node-detail-noisy-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)

    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "planner-s-01",
                "kind": "planner",
                "role": "planner",
                "state": "completed",
                "task_region_id": "implementation",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "plan-1",
                "record_kind": "output",
                "record_type": "analysis_summary",
                "producer_node_id": "planner-s-01",
                "port": "planning_summary",
                "schema": "AnalysisSummary",
                "value": {
                    "summary": "target planner body",
                    "source_record_ids": [],
                    "lossy": False,
                    "omitted_details": [],
                },
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-s-01-t-01",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "implementation",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective-graph-health",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "corrective",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-graph-health",
                "kind": "check",
                "role": "final_check",
                "state": "ready",
                "task_region_id": "final-invariant",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "noise-worker",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "noise",
            },
        ),
        *[
            _event(
                "output_record_accepted",
                {
                    "record_id": f"noise-{index}",
                    "record_kind": "output",
                    "record_type": "candidate",
                    "producer_node_id": "noise-worker",
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "candidate_id": f"noise-{index}",
                    "value": {"summary": "x" * 4096},
                },
            )
            for index in range(40)
        ],
    ]

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    async with session_factory() as session:
        noise_position = await session.scalar(
            select(EventV2Model.version)
            .where(EventV2Model.aggregate_id == f"graph:{run_id}")
            .where(EventV2Model.event_type == "output_record_accepted")
            .where(EventV2Model.version > 3)
            .order_by(EventV2Model.version)
            .limit(1)
        )
        assert noise_position is not None
        await session.execute(
            update(EventV2Model)
            .where(EventV2Model.aggregate_id == f"graph:{run_id}")
            .where(EventV2Model.version == noise_position)
            .values(payload="{not-json")
        )
        await session.commit()

    summary_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/planner-s-01")
    assert summary_resp.status_code == 200

    full_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/planner-s-01?payload_mode=full")
    assert full_resp.status_code == 200
    full = full_resp.json()
    assert full["output_records"][0]["value"]["summary"] == "target planner body"
    assert all(record["producer_node_id"] == "planner-s-01" for record in full["output_records"])
    assert all(
        event["payload"].get("producer_node_id", "planner-s-01") == "planner-s-01"
        for event in full["events"]
    )
    assert all("value" not in event["payload"] for event in full["events"])


@pytest.mark.slow
async def test_full_node_detail_uses_summary_owner_contract_for_nested_collections(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-node-detail-shared-owner-{uuid4().hex[:8]}"
    node_id = "verifier-shared-owner"
    grades = [
        {
            "requirement_id": f"requirement-{index:03d}",
            "grade": "A",
            "reason": f"reason-{index:03d}",
        }
        for index in range(201)
    ]
    await _save_manual_graph_run(app, run_id)
    events = [
        _event(
            "node_created",
            {
                "node_id": node_id,
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-shared-owner",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": node_id,
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-shared-owner",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": grades},
            },
        ),
    ]
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        graph_store = GraphEventStore(session)
        await graph_store.append_events(run_id, 0, events)
        await session.execute(
            delete(GraphNodeDetailSummaryModel).where(GraphNodeDetailSummaryModel.run_id == run_id)
        )
        await graph_store.rebuild_node_detail_summaries(run_id)
        stored_events = await graph_store.read_run(run_id)
        stored_record = next(
            event.payload for event in stored_events if event.event_type == "output_record_accepted"
        )
        assert len(stored_record["value"]["grades"]) == 201
        await session.commit()

    summary_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{node_id}")
    full_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/{node_id}?payload_mode=full")
    assert summary_resp.status_code == 200
    assert full_resp.status_code == 200
    summary = summary_resp.json()
    summary_value = summary["output_records"][0]["value"]
    assert "__truncated_fields" not in summary_value
    assert len(summary_value["grades"]["value"]) == 50
    assert summary["truncated"] is True
    assert "sha256:" in summary["next_cursor"]
    value_meta = summary["collection_meta"]["output_records"]["fields"][
        "verification-shared-owner.value"
    ]
    assert value_meta["truncated"] is True
    assert value_meta["next_cursor"].startswith("sha256:")
    assert value_meta["original_bytes"] > 0
    assert len(value_meta["sha256"]) == 64

    full = full_resp.json()
    full_record = full["output_records"][0]
    assert full_record["record_id"] == "verification-shared-owner"
    assert full_record["record_type"] == "verification_report"
    assert full_record["candidate_id"] == "candidate-shared-owner"
    assert full_record["outcome"] == "passed"
    assert len(full_record["value"]["grades"]["value"]) == 50
    assert full["truncated"] is True
    full_value_meta = full["collection_meta"]["output_records"]["fields"][
        "verification-shared-owner.value"
    ]
    assert full_value_meta["truncated"] is True
    assert full_value_meta["next_cursor"].startswith("sha256:")
    assert full_value_meta["original_bytes"] > 0
    assert len(full_value_meta["sha256"]) == 64
    assert len(full_resp.content) <= 262_144


@pytest.mark.slow
async def test_fresh_control_and_topology_readbacks_preserve_runtime_controls(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-control-topology-{uuid4().hex[:8]}"
    await _seed_control_topology_graph_run(app, run_id)
    await _finish_archival_maintenance(app, run_id)

    node_resp = await client.get(f"/api/runs/{run_id}/graph/nodes/worker-control")
    full_node_resp = await client.get(
        f"/api/runs/{run_id}/graph/nodes/worker-control?payload_mode=full"
    )
    topology_resp = await client.get(f"/api/runs/{run_id}/graph/topology")
    events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")

    assert node_resp.status_code == 200
    assert full_node_resp.status_code == 200
    assert topology_resp.status_code == 200
    assert events_resp.status_code == 200

    node = node_resp.json()
    full_node = full_node_resp.json()
    expected_controls = {
        "resource_claims": [{"mode": "write", "scope": "paths", "paths": ["src/"]}],
        "allowed_actions": ["submit", "record_heartbeat"],
        "preconditions": ["candidate_bound", "no_active_conflicts"],
        "command_definition": {
            "id": "worker-command",
            "cmd": "uv run pytest tests/unit/test_graph_scheduler_view.py -q",
            "source": "test",
        },
    }
    for key, expected in expected_controls.items():
        assert node[key] == expected
        assert full_node[key] == expected

    topology = topology_resp.json()
    assert topology["event_count"] == len(events_resp.json()) == 7
    edge = next(edge for edge in topology["edges"] if edge["edge_id"] == "edge-control-candidate")
    assert edge["metadata"] == {
        "binding_policy": "bind_latest",
        "freshness_policy": "latest_only",
        "prompt_hydration_policy": "artifact_reference",
        "metadata": {"purpose": "verify bound candidate"},
    }
    assert edge["binding"] == {
        "edge_id": "edge-control-candidate",
        "to_node_id": "verifier-control",
        "to_port": "candidate_under_test",
        "record_ids": ["candidate-control"],
        "bound_at_position": 7,
        "record_bound_positions": {"candidate-control": 7},
        "binding_policy": "bind_latest",
        "trigger": "record_accepted",
    }
    assert edge["bound_records"] == [
        {
            "record_id": "candidate-control",
            "record_type": "candidate",
            "record_kind": "output",
            "schema": "ImplementationCandidate",
            "producer_node_id": "worker-control",
            "producer_port": "candidate",
            "position": 6,
        }
    ]


@pytest.mark.slow
async def test_callback_lifecycle_readbacks_cover_heartbeat_cancel_artifact_and_failure(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-callback-lifecycle-{uuid4().hex[:8]}"
    await _seed_callback_lifecycle_graph_run(app, run_id)

    graph_resp = await client.get(f"/api/runs/{run_id}/graph")
    scheduler_resp = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    node_resp = await client.get(
        f"/api/runs/{run_id}/graph/nodes/worker-callback?payload_mode=full"
    )
    events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")

    assert graph_resp.status_code == 200
    assert scheduler_resp.status_code == 200
    assert node_resp.status_code == 200
    assert events_resp.status_code == 200

    graph = graph_resp.json()
    scheduler = scheduler_resp.json()
    node = node_resp.json()
    events = events_resp.json()
    event_types = [event["event_type"] for event in events]

    assert graph["run_state"] == "cancelling"
    assert graph["node_states"]["worker-callback"] == "cancelled"
    assert graph["leases"]["lease-callback"]["state"] == "revoked"
    assert graph["leases"]["lease-callback"]["expires_at"] == "2026-01-01T00:02:00+00:00"
    assert scheduler["leases"] == {"active": [], "suspended": []}
    assert scheduler["scheduler"] == {
        "ready": [],
        "blocked": [],
        "waiting_resources": [],
        "waiting_gates": [],
    }

    assert "heartbeat_recorded" in event_types
    assert "lease_renewed" in event_types
    assert "lease_revoked" in event_types
    assert any(record["record_type"] == "artifact_reference" for record in node["output_records"])
    assert any(record["record_type"] == "failure_record" for record in node["output_records"])
    callback_events = [event["event_type"] for event in node["callback_history"]]
    assert callback_events == []
    node_event_types = [event["event_type"] for event in node["events"]]
    assert "heartbeat_recorded" in node_event_types
    assert "lease_revoked" in node_event_types


@pytest.mark.slow
async def test_patch_attempt_readback_surfaces_rejected_patch_diagnostics(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-patch-probe-{uuid4().hex[:8]}"
    await _seed_rejected_patch_graph_run(app, run_id)

    patches_resp = await client.get(f"/api/runs/{run_id}/graph/patches")
    events_resp = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")

    assert patches_resp.status_code == 200
    assert events_resp.status_code == 200
    events = events_resp.json()
    assert [event["event_type"] for event in events] == ["graph_patch_rejected"]

    body = patches_resp.json()
    assert body["run_id"] == run_id
    assert body["current_graph_position"] == 1
    assert len(body["attempts"]) == 1
    attempt = body["attempts"][0]
    assert attempt["patch_id"] == "patch-bad-request"
    assert attempt["proposed_by_node_id"] == "planner-1"
    assert attempt["base_graph_position"] is None
    assert attempt["current_graph_position"] == 1
    assert attempt["status"] == "rejected"
    assert attempt["rejected_event_id"] == events[0]["event_id"]
    assert attempt["rejected_position"] == 1
    assert attempt["created_node_ids"] == []
    assert attempt["created_edge_ids"] == []
    assert attempt["diagnostics"]["actor_role"] == "planner"
    assert events[0]["payload"]["base_graph_position"] == -1
    assert "invalid_request_record" in attempt["rejection_reason"]
    assert "payload [value_error]" in attempt["rejection_reason"]


@pytest.mark.slow
async def test_node_detail_404_for_unknown_node(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-node-detail-404"
    await _seed_graph_run(app, run_id)

    response = await client.get(f"/api/runs/{run_id}/graph/nodes/nonexistent")
    assert response.status_code == 404


@pytest.mark.slow
async def test_node_detail_missing_current_owner_row_is_retryable_without_rebuild(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A broken compact row never makes a public GET replay or mutate history."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-node-detail-missing-owner-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)

    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        owner_row = (
            await session.execute(
                select(GraphNodeDetailSummaryModel)
                .where(GraphNodeDetailSummaryModel.run_id == run_id)
                .order_by(GraphNodeDetailSummaryModel.node_id)
                .limit(1)
            )
        ).scalar_one()
        node_id = owner_row.node_id
        checkpoint = await session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert checkpoint is not None
        assert snapshot is not None
        checkpoint_position = checkpoint.position
        snapshot_position = snapshot.position
        await session.execute(
            delete(GraphNodeDetailSummaryModel).where(
                GraphNodeDetailSummaryModel.run_id == run_id,
                GraphNodeDetailSummaryModel.node_id == node_id,
            )
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/graph/nodes/{node_id}")

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "read_model_unavailable",
        "run_id": run_id,
        "read_model": "graph_node_detail_summaries",
        "current_position": checkpoint_position,
        "reason": "missing_owner_row",
        "retryable": True,
    }

    async with session_factory() as session:
        assert (
            await session.get(
                GraphNodeDetailSummaryModel,
                {"run_id": run_id, "node_id": node_id},
            )
            is None
        )
        checkpoint = await session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert checkpoint is not None
        assert snapshot is not None
        assert checkpoint.position == checkpoint_position
        assert snapshot.position == snapshot_position


@pytest.mark.slow
async def test_is_graph_backed_flag_in_run_response(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture

    run_id = "graph-backed-flag"
    await _seed_graph_run(app, run_id)

    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    assert response.json()["is_graph_backed"] is True

    list_response = await client.get("/api/runs")
    assert list_response.status_code == 200
    runs = list_response.json()["runs"]
    run_entry = next(run for run in runs if run["id"] == run_id)
    assert run_entry["is_graph_backed"] is True


@pytest.mark.slow
async def test_is_graph_backed_false_for_legacy_run(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"legacy-run-{uuid4().hex[:8]}"
    run = create_run_from_routine(
        _routine(),
        repo_name="graph-api-legacy-repo",
        source_branch="main",
    )
    run.id = run_id
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    assert response.json()["is_graph_backed"] is False

    list_response = await client.get("/api/runs")
    assert list_response.status_code == 200
    runs = list_response.json()["runs"]
    run_entry = next(run for run in runs if run["id"] == run_id)
    assert run_entry["is_graph_backed"] is False


@pytest.mark.slow
async def test_graph_events_from_position(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture

    run_id = "graph-events-position"
    await _seed_graph_run(app, run_id)

    response = await client.get(f"/api/runs/{run_id}/graph/events?from_position=2")
    assert response.status_code == 200
    events = response.json()

    # Ensure the endpoint enforces floor-position filtering and ordering.
    assert all(event["position"] >= 2 for event in events)
    assert events == sorted(events, key=lambda item: item["position"])


@pytest.mark.slow
@pytest.mark.asyncio
async def test_graph_events_have_bounded_consistent_pagination(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-events-pagination-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            await GraphEventStore(session).append_events(
                run_id,
                0,
                [
                    _event(
                        "node_created",
                        {
                            "node_id": f"worker-{position}",
                            "kind": "worker",
                            "state": "planned",
                        },
                    )
                    for position in range(1, 53)
                ],
            )

    default_page = await client.get(f"/api/runs/{run_id}/graph/events")
    assert default_page.status_code == 200
    assert [event["position"] for event in default_page.json()] == list(range(1, 51))
    assert default_page.headers["X-Has-More"] == "true"
    assert default_page.headers["X-Next-Position"] == "51"
    assert default_page.headers["X-Truncated-By-Bytes"] == "false"

    for payload_mode in ("summary", "full"):
        first = await client.get(
            f"/api/runs/{run_id}/graph/events",
            params={"payload_mode": payload_mode, "limit": 2},
        )
        second = await client.get(
            f"/api/runs/{run_id}/graph/events",
            params={
                "payload_mode": payload_mode,
                "limit": 2,
                "from_position": first.headers["X-Next-Position"],
            },
        )
        assert [event["position"] for event in first.json()] == [1, 2]
        assert [event["position"] for event in second.json()] == [3, 4]
        assert first.headers["X-Has-More"] == second.headers["X-Has-More"] == "true"

        final = await client.get(
            f"/api/runs/{run_id}/graph/events",
            params={"payload_mode": payload_mode, "from_position": 52, "limit": 2},
        )
        assert [event["position"] for event in final.json()] == [52]
        assert final.headers["X-Has-More"] == "false"
        assert final.headers["X-Next-Position"] == "null"

        empty = await client.get(
            f"/api/runs/{run_id}/graph/events",
            params={"payload_mode": payload_mode, "from_position": 53, "limit": 2},
        )
        assert empty.json() == []
        assert empty.headers["X-Has-More"] == "false"
        assert empty.headers["X-Next-Position"] == "null"

    for invalid_limit in (0, -1, 101):
        response = await client.get(
            f"/api/runs/{run_id}/graph/events",
            params={"limit": invalid_limit},
        )
        assert response.status_code == 422


@pytest.mark.slow
@pytest.mark.asyncio
async def test_graph_full_events_truthfully_bound_payloads_above_the_rendered_byte_cap(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-events-oversized-{uuid4().hex[:8]}"
    await _save_manual_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    oversized_value = "x" * 20_000
    async with session_factory() as session:
        async with session.begin():
            await GraphEventStore(session).append_events(
                run_id,
                0,
                [
                    _event(
                        "callback_accepted",
                        {
                            "node_id": "oversized-node",
                            "payload": {"oversized_value": oversized_value},
                        },
                    )
                ],
            )

    response = await client.get(
        f"/api/runs/{run_id}/graph/events",
        params={"payload_mode": "full", "limit": 1},
    )

    assert response.status_code == 200
    event = response.json()[0]
    assert event["event_id"].startswith("callback_accepted-")
    payload = event["payload"]
    assert payload["node_id"] == "oversized-node"
    assert payload["lease_id"] == "lease-1"
    assert payload["lease_generation"] == 1
    assert payload["execution_id"] == "execution-1"
    assert payload["idempotency_key"] == "fixture-callback"
    assert payload["reason"] == "accepted"
    bounded_value = payload["payload"]["oversized_value"]
    assert bounded_value["truncated"] is True
    assert bounded_value["value"].startswith("sha256:")
    assert bounded_value["original_bytes"] > len(oversized_value)
    assert len(bounded_value["sha256"]) == 64
    assert event["payload_truncated"] is True
    assert event["payload_original_bytes"] > len(oversized_value)
    assert len(event["payload_sha256"]) == 64
    assert response.headers["X-Has-More"] == "false"
    assert response.headers["X-Next-Position"] == "null"


@pytest.mark.graph_qualification
async def test_resume_requires_explicit_confirmation_before_skipping_graph_question(
    _shared_app_fixture,
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "resume-confirm-skipped-question"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.runner_type = "cli_subprocess"
        row.runner_config = {"command": "scripted"}
        store = GraphEventStore(session)
        projection, _, _ = await store.load_projection_with_tail(run_id)
        lease = next(iter(leases_view(projection).values()))
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id=lease.node_id,
            task_id="task-1",
            step_id="step-1",
            execution_id=lease.execution_id,
            attempt_num=1,
            request_id="resume-unanswered",
            questions=[
                ClarificationQuestion(id="q", question="Choose a path", question_type="free_text")
            ],
            requested_at=FakeClock().now(),
        )
        await session.commit()

    async def make_service(session):
        return WorkflowService(session)

    await SignalConsumer(app.state.session_factory, make_service)._process_run(run_id)
    response = await client.post(f"/api/runs/{run_id}/resume")
    assert response.status_code == 409, response.text
    assert "detail" in response.json(), response.text
    assert response.json()["detail"]["confirmation_required"] is True
    async with app.state.session_factory() as session:
        history = await read_graph_clarifications(session, run_id, "task-1", step_id="step-1")
        assert history[0].responded_at is None
    confirmed = await client.post(
        f"/api/runs/{run_id}/resume", json={"confirm_skip_clarifications": True}
    )
    assert confirmed.status_code == 202, confirmed.text
    async with app.state.session_factory() as session:
        history = await read_graph_clarifications(session, run_id, "task-1", step_id="step-1")
        assert history[0].answers[0].skipped is True
        assert "(skipped)" in history[0].decisions[0].decision


@pytest.mark.graph_qualification
async def test_run_summary_reports_canonical_active_attempt_instead_of_zero(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-api-active-attempt-summary"
    await _seed_graph_run(app, run_id)
    session_factory = app.state.session_factory
    async with session_factory() as session:
        repo = RunRepository(session)
        run = await repo.get(run_id)
        run.routine_embedded = _routine().model_dump(mode="json")
        await persist_run_fixture(session, run)
        await session.commit()
    async with session_factory() as session:
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        leases = [lease for lease in leases_view(projection).values() if lease.state == "active"]
        assert len(leases) == 1
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    tasks = [task for step in response.json()["steps"] for task in step["tasks"]]
    assert tasks[0]["current_attempt"] == 1
    assert tasks[0]["graph_progress_available"] is True


@pytest.mark.graph_qualification
async def test_supported_topology_preserves_owner_and_node_read_rejects_stale_position(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-api-task-owner-position"
    await _seed_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        await GraphEventStore(session).rebuild_archival_views(run_id)
        await session.commit()
    topology = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert topology.status_code == 200
    worker = next(node for node in topology.json()["nodes"] if node["kind"] == "worker")
    assert worker["task_region_id"] == task_region_id("step-1", "task-1")
    stale = await client.get(
        f"/api/runs/{run_id}/graph/nodes/{worker['node_id']}?expected_position=0"
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "expected_position_mismatch"


@pytest.mark.graph_qualification
async def test_current_grade_does_not_carry_forward_from_a_failed_previous_attempt(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    """Retained attempt2 grades remain history while current attempt3 has unavailable grades."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "graph-grade-provenance"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        run = await RunRepository(session).get(run_id)
        run.routine_embedded = _routine().model_dump(mode="json")
        await persist_run_fixture(session, run)
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created",
                    {
                        "node_id": "worker",
                        "kind": "worker",
                        "state": "completed",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 2,
                    },
                ),
                _event(
                    "output_record_accepted",
                    {
                        "record_id": "candidate",
                        "record_kind": "output",
                        "producer_node_id": "worker",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "attempt_number": 2,
                        "value": {"summary": "retained candidate"},
                    },
                ),
                _event(
                    "node_created",
                    {
                        "node_id": "verifier",
                        "kind": "verifier",
                        "state": "completed",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 2,
                    },
                ),
                _verification_report_accepted(
                    node_id="verifier",
                    candidate_id="candidate",
                    record_id="report",
                    outcome="failed",
                    value={
                        "outcome": "failed",
                        "grades": [{"requirement_id": "req-1", "grade": "C"}],
                    },
                ),
            ],
        )
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    assert response.json()["steps"][0]["tasks"][0]["grade_summary"][0]["grade"] == "C"
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            await store.current_position(run_id),
            [
                _event(
                    "node_state_changed",
                    {"node_id": "verifier", "new_state": "running", "attempt_number": 3},
                )
            ],
        )
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    task = response.json()["steps"][0]["tasks"][0]
    assert task["current_attempt"] == 3
    assert task["attempts_summary"] == [
        {"attempt_num": 2, "outcome": "failed"},
        {"attempt_num": 3, "outcome": None},
    ]
    assert task["grade_summary"][0]["grade"] is None
    async with app.state.session_factory() as session:
        await GraphEventStore(session).rebuild_read_models(run_id)
        await session.commit()
    assert (await client.get(f"/api/runs/{run_id}")).json()["steps"][0]["tasks"][0] == task


@pytest.mark.graph_qualification
async def test_dynamic_progress_preserves_retry_policy_and_compound_clarifications(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "dynamic-progress-compound"
    await _save_manual_graph_run(app, run_id)
    routine = _routine()
    planner = RoutineConfig.model_validate(
        {"id": "p", "name": "P", "steps": [{"id": "plan", "kind": "planner", "title": "Plan"}]}
    ).steps[0]
    routine = routine.model_copy(update={"steps": [*routine.steps, planner]})
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        events = [_event("run_lifecycle_changed", {"to_state": "active"})]
        for step_id in ["step-1", "generated-a", "generated-b"]:
            events.extend(
                [
                    _event(
                        "node_created",
                        {
                            "node_id": f"worker-{step_id}",
                            "kind": "worker",
                            "role": "builder",
                            "state": "running",
                            "task_region_id": task_region_id(step_id, "task-1"),
                            "attempt_number": 2,
                            "max_attempts": 5,
                            "step_id": step_id,
                            "task_id": "task-1",
                        },
                    ),
                    _event(
                        "lease_granted",
                        {
                            "node_id": f"worker-{step_id}",
                            "lease_id": f"lease-{step_id}",
                            "generation": 1,
                            "execution_id": f"exec-{step_id}",
                        },
                    ),
                ]
            )
        events.extend(
            [
                _event(
                    "node_created",
                    {
                        "node_id": "worker-exhausted",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "exhausted"),
                        "attempt_number": 2,
                        "max_attempts": 3,
                        "step_id": "step-1",
                        "task_id": "exhausted",
                    },
                ),
                _event(
                    "node_state_changed",
                    {
                        "node_id": "worker-exhausted",
                        "new_state": "failed",
                        "reason": "max_attempts_exhausted",
                        "attempt_number": 3,
                    },
                ),
            ]
        )
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()
    for step_id in ["step-1", "generated-a", "generated-b"]:
        async with app.state.session_factory() as session:
            await request_graph_clarification(
                session,
                SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
                run_id=run_id,
                node_id=f"worker-{step_id}",
                task_id="task-1",
                step_id=step_id,
                execution_id=f"exec-{step_id}",
                attempt_num=2,
                request_id=f"request-{step_id}",
                questions=[
                    ClarificationQuestion(
                        id=f"question-{step_id}", question="Which path?", question_type="free_text"
                    )
                ],
                requested_at=FakeClock().now(),
            )
            await session.commit()
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200
    steps = {step["config_id"]: step for step in response.json()["steps"]}
    tasks = {task["task_region_id"]: task for step in steps.values() for task in step["tasks"]}
    assert tasks[task_region_id("generated-a", "task-1")]["max_attempts"] == 5
    assert tasks[task_region_id("generated-a", "task-1")]["current_attempt"] == 2
    assert tasks[task_region_id("step-1", "exhausted")]["max_attempts"] == 3
    assert tasks[task_region_id("step-1", "exhausted")]["current_attempt"] == 3
    assert tasks[task_region_id("step-1", "exhausted")]["status"] == "failed"
    assert tasks[task_region_id("step-1", "exhausted")]["graph_disposition"] == "retry_exhausted"
    for step_id in ["step-1", "generated-a", "generated-b"]:
        region = task_region_id(step_id, "task-1")
        assert tasks[region]["pending_clarification_count"] == 1
        assert tasks[region]["pending_action_type"] == "clarification"
        assert tasks[region]["step_id"] == step_id
    assert steps["step-1"]["pending_action_count"] == 1
    assert steps["graph-generated"]["pending_action_count"] == 2

    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.rebuild_read_models(run_id)
        await store.rebuild_archival_views(run_id)
        await session.commit()
    rebuilt = await client.get(f"/api/runs/{run_id}")
    assert rebuilt.status_code == 200
    assert rebuilt.json()["steps"] == response.json()["steps"]

    async with app.state.session_factory() as session:
        checkpoint = await session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        assert checkpoint is not None
        checkpoint.position = 0
        await session.commit()
    unavailable = await client.get(f"/api/runs/{run_id}")
    assert unavailable.status_code == 200
    assert unavailable.json()["graph_step_summary_available"] is False
    assert unavailable.json()["steps"] == []
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.rebuild_read_models(run_id)
        await store.rebuild_archival_views(run_id)
        await session.commit()
    restored = await client.get(f"/api/runs/{run_id}")
    assert restored.status_code == 200
    assert restored.json()["steps"] == response.json()["steps"]


async def _assert_typed_agent_death_exhaustion_survives_api_rebuild(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], reason: str
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "typed-exhaustion-" + reason.replace(" ", "-")
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        store = GraphEventStore(session)
        await store.append_events(
            run_id,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created",
                    {
                        "node_id": "worker",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 3,
                        "max_attempts": 3,
                    },
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "worker",
                        "lease_id": "lease",
                        "generation": 1,
                        "execution_id": "exec",
                    },
                ),
            ],
        )
        await session.commit()
        position = await store.current_position(run_id)
    controller = GraphController(
        app.state.session_factory, FakeClock(), _RunSeedIdGenerator(run_id), auto_dispatch=False
    )
    result = await controller.handle_command(
        run_id,
        position,
        "agent_died",
        {"lease_id": "lease", "execution_id": "exec", "reason": reason},
    )
    assert any(e.payload.get("trigger") == "max_attempts_exhausted" for e in result.events)
    for rebuild in [False, True]:
        if rebuild:
            async with app.state.session_factory() as session:
                store = GraphEventStore(session)
                await store.rebuild_read_models(run_id)
                await store.rebuild_archival_views(run_id)
                await session.commit()
        response = await client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        task = response.json()["steps"][0]["tasks"][0]
        assert task["status"] == "failed"
        assert task["graph_disposition"] == "retry_exhausted"
        assert task["graph_blockers"] == [reason]
        assert (task["current_attempt"], task["max_attempts"]) == (3, 3)


async def _assert_exhausted_history_cannot_override_current_region_work(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], replacement: str
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "exhaustion-history-" + replacement
    if replacement == "accepted":
        await _seed_worker_verifier_cycle(app, run_id)
    else:
        await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        store = GraphEventStore(session)
        events = [
            _event(
                "node_created",
                {
                    "node_id": "historical-exhausted",
                    "kind": "worker",
                    "role": "builder",
                    "state": "running",
                    "task_region_id": task_region_id("step-1", "task-1"),
                    "step_id": "step-1",
                    "task_id": "task-1",
                    "attempt_number": 3,
                    "max_attempts": 3,
                },
            ),
            _event(
                "node_state_changed",
                {
                    "node_id": "historical-exhausted",
                    "new_state": "failed",
                    "reason": "max_attempts_exhausted",
                    "attempt_number": 3,
                },
            ),
        ]
        if replacement != "accepted":
            events += [
                _event(
                    "node_created",
                    {
                        "node_id": "replacement",
                        "kind": "worker",
                        "role": "builder",
                        "state": replacement,
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 4,
                        "max_attempts": 5,
                    },
                ),
            ]
            if replacement == "running":
                events.append(
                    _event(
                        "lease_granted",
                        {
                            "node_id": "replacement",
                            "lease_id": "replacement-lease",
                            "generation": 1,
                            "execution_id": "replacement-exec",
                        },
                    )
                )
        await store.append_events(run_id, await store.current_position(run_id), events)
        await session.commit()
    for rebuild in [False, True]:
        if rebuild:
            async with app.state.session_factory() as session:
                store = GraphEventStore(session)
                await store.rebuild_read_models(run_id)
                await store.rebuild_archival_views(run_id)
                await session.commit()
        response = await client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        task = response.json()["steps"][0]["tasks"][0]
        assert (
            task["status"]
            == {"running": "building", "ready": "pending", "accepted": "completed"}[replacement]
        )
        assert task["graph_disposition"] is None
        assert "max_attempts_exhausted" not in task["graph_blockers"]
        assert task["graph_node_states"]["historical-exhausted"] == "failed"
        if replacement != "accepted":
            assert (task["current_attempt"], task["max_attempts"]) == (4, 5)


@pytest.mark.graph_qualification
async def test_typed_agent_death_exhaustion_process_exit(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    await _assert_typed_agent_death_exhaustion_survives_api_rebuild(
        _shared_app_fixture, "process_exit"
    )


@pytest.mark.graph_qualification
async def test_typed_agent_death_exhaustion_wording(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    await _assert_typed_agent_death_exhaustion_survives_api_rebuild(
        _shared_app_fixture, "worker lost unexpectedly"
    )


@pytest.mark.graph_qualification
async def test_exhausted_history_cannot_override_running(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    await _assert_exhausted_history_cannot_override_current_region_work(
        _shared_app_fixture, "running"
    )


@pytest.mark.graph_qualification
async def test_exhausted_history_cannot_override_ready(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    await _assert_exhausted_history_cannot_override_current_region_work(
        _shared_app_fixture, "ready"
    )


@pytest.mark.graph_qualification
async def test_exhausted_history_cannot_override_accepted(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    await _assert_exhausted_history_cannot_override_current_region_work(
        _shared_app_fixture, "accepted"
    )


@pytest.mark.graph_qualification
async def test_old_current_node_progress_cache_is_unavailable_until_owner_rebuild(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    await _assert_typed_agent_death_exhaustion_survives_api_rebuild(
        _shared_app_fixture, "old cache probe"
    )
    run_id = "typed-exhaustion-old-cache-probe"
    async with app.state.session_factory() as session:
        row = await session.get(
            GraphNodeDetailSummaryModel, {"run_id": run_id, "node_id": "worker"}
        )
        assert row is not None
        prompt = dict(row.prompt_summary)
        prompt["_graph_read_contract"] = {**prompt["_graph_read_contract"], "revision": 5}
        prompt["task_progress"] = {
            key: value for key, value in prompt["task_progress"].items() if key != "failure_trigger"
        }
        row.prompt_summary = prompt
        await session.commit()
    for _ in range(2):
        response = await client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        task = response.json()["steps"][0]["tasks"][0]
        assert task["graph_progress_available"] is False
        assert task["graph_disposition"] is None
    async with app.state.session_factory() as session:
        row = await session.get(
            GraphNodeDetailSummaryModel, {"run_id": run_id, "node_id": "worker"}
        )
        assert row is not None
        assert row.prompt_summary["_graph_read_contract"]["revision"] == 5
        store = GraphEventStore(session)
        await store.rebuild_read_models(run_id)
        await store.rebuild_archival_views(run_id)
        await session.commit()
    task = (await client.get(f"/api/runs/{run_id}")).json()["steps"][0]["tasks"][0]
    assert task["graph_progress_available"] is True
    assert task["graph_disposition"] == "retry_exhausted"


@pytest.mark.graph_qualification
async def test_explicit_other_failure_trigger_cannot_be_overridden_by_display_wording(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "non-exhausted-typed-failure"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": "worker",
                        "kind": "worker",
                        "role": "builder",
                        "state": "running",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 1,
                        "max_attempts": 3,
                    },
                ),
                _event(
                    "node_state_changed",
                    {
                        "node_id": "worker",
                        "new_state": "failed",
                        "trigger": "nonretryable_runner_failure",
                        "reason": "max_attempts_exhausted",
                    },
                ),
            ],
        )
        await session.commit()
    task = (await client.get(f"/api/runs/{run_id}")).json()["steps"][0]["tasks"][0]
    assert task["graph_disposition"] is None
    assert task["status"] == "pending"
    assert task["graph_blockers"] == ["max_attempts_exhausted"]


@pytest.mark.graph_qualification
async def test_ready_revision_worker_preserves_current_verifier_blockers(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = "ready-revision-preserves-blockers"
    await _save_manual_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        row = await session.get(RunModel, run_id)
        assert row is not None
        row.routine_embedded = _routine().model_dump(mode="json", by_alias=True)
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event(
                    "node_created",
                    {
                        "node_id": "worker",
                        "kind": "worker",
                        "state": "completed",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 2,
                    },
                ),
                _event(
                    "output_record_accepted",
                    {
                        "record_id": "candidate",
                        "record_kind": "output",
                        "producer_node_id": "worker",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "attempt_number": 2,
                        "value": {"summary": "retained candidate"},
                    },
                ),
                _event(
                    "node_created",
                    {
                        "node_id": "verifier",
                        "kind": "verifier",
                        "state": "completed",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 2,
                    },
                ),
                _verification_report_accepted(
                    node_id="verifier",
                    candidate_id="candidate",
                    record_id="report",
                    outcome="failed",
                    value={
                        "outcome": "failed",
                        "reason": "Revise implementation",
                        "grades": [
                            {
                                "requirement_id": "req-1",
                                "grade": "C",
                                "reason": "Missing error handling",
                            }
                        ],
                    },
                ),
                _event(
                    "verification_failed",
                    {
                        "verifier_node_id": "verifier",
                        "candidate_id": "candidate",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "record_id": "report",
                        "value": {
                            "outcome": "failed",
                            "reason": "Revise implementation",
                            "grades": [
                                {
                                    "requirement_id": "req-1",
                                    "grade": "C",
                                    "reason": "Missing error handling",
                                }
                            ],
                        },
                    },
                ),
                _event(
                    "node_created",
                    {
                        "node_id": "retry-worker",
                        "kind": "worker",
                        "state": "ready",
                        "task_region_id": task_region_id("step-1", "task-1"),
                        "step_id": "step-1",
                        "task_id": "task-1",
                        "attempt_number": 3,
                        "max_attempts": 5,
                    },
                ),
            ],
        )
        await session.commit()
    task = (await client.get(f"/api/runs/{run_id}")).json()["steps"][0]["tasks"][0]
    assert task["graph_state"] == "needs_revision"
    assert task["graph_blockers"] == ["Revise implementation", "Missing error handling"]
    assert task["graph_disposition"] is None
    assert (task["current_attempt"], task["max_attempts"]) == (3, 5)
    assert task["grade_summary"][0]["grade"] is None
    assert task["attempts_summary"] == [
        {"attempt_num": 2, "outcome": "failed"},
        {"attempt_num": 3, "outcome": None},
    ]
