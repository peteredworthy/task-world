"""Unit tests for SignalConsumer using concrete recording fakes."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator.db import Base
from orchestrator.db import (
    EventV2Model,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
)
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import GraphEventStore, read_graph_lifecycle_view
from orchestrator.workflow import (
    SignalConsumer,
    runtime_observation_progress_facts,
    WorkflowSignal,
)
from orchestrator.config import AgentRunnerType
from orchestrator.state.errors import RunNotFoundError


@dataclass
class ServiceRun:
    agent_runner_type: Any = AgentRunnerType.CLI_SUBPROCESS
    agent_runner_config: dict[str, Any] = field(default_factory=dict)
    status: str = "active"
    pause_reason: str | None = None
    last_error: str | None = None


class RecordingWorkflowService:
    def __init__(self, *, fail_methods: set[str] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.fail_methods = fail_methods or set()
        self.run = ServiceRun()

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if name in self.fail_methods:
            raise RuntimeError(f"{name} failed")

    async def apply_start_run(self, run_id: str) -> ServiceRun:
        self._record("apply_start_run", run_id)
        return self.run

    async def apply_resume_run(
        self,
        run_id: str,
        *,
        agent_runner_type: Any = None,
        agent_runner_config: dict[str, Any] | None = None,
        resume_strategy: str | None = None,
        resume_signal_position: int | None = None,
    ) -> ServiceRun:
        self._record(
            "apply_resume_run",
            run_id,
            agent_runner_type=agent_runner_type,
            agent_runner_config=agent_runner_config,
            resume_strategy=resume_strategy,
            resume_signal_position=resume_signal_position,
        )
        self.run.status = "active"
        return self.run

    async def apply_pause_run(
        self,
        run_id: str,
        *,
        reason: str,
        error_detail: str | None = None,
        refresh_existing: bool = True,
    ) -> ServiceRun:
        self._record("apply_pause_run", run_id, reason=reason, error_detail=error_detail)
        return self.run

    async def apply_cancel_run(self, run_id: str, *, reason: str | None = None) -> ServiceRun:
        self._record("apply_cancel_run", run_id, reason=reason)
        return self.run

    async def apply_submission(self, run_id: str, task_id: str) -> ServiceRun:
        self._record("apply_submission", run_id, task_id)
        return self.run

    async def apply_verification(self, run_id: str, task_id: str) -> ServiceRun:
        self._record("apply_verification", run_id, task_id)
        return self.run

    async def get_run(self, run_id: str) -> ServiceRun:
        self._record("get_run", run_id)
        return self.run

    async def reserve_legacy_resume_rearm(self, run_id: str) -> ServiceRun:
        self._record("reserve_legacy_resume_rearm", run_id)
        return self.run


class ServiceFactory:
    def __init__(self, service: RecordingWorkflowService) -> None:
        self.service = service
        self.calls = 0

    async def __call__(self, session: Any) -> RecordingWorkflowService:
        self.calls += 1
        return self.service


class RecordingPreparer:
    def __init__(self, *, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(self, run_id: str, payload: dict[str, Any] | None = None) -> bool:
        self.calls.append((run_id, payload))
        return self.result


def _calls(service: RecordingWorkflowService, name: str) -> list[tuple[tuple[Any, ...], dict]]:
    return [(args, kwargs) for call_name, args, kwargs in service.calls if call_name == name]


def _consumer(
    session_factory: async_sessionmaker,
    service: RecordingWorkflowService | None = None,
    preparer: RecordingPreparer | None = None,
) -> SignalConsumer:
    return SignalConsumer(
        session_factory,
        ServiceFactory(service or RecordingWorkflowService()),
        workflow_preparer=preparer,
    )


@pytest.mark.parametrize("fast_loop", ["poll", "reconcile"])
async def test_running_consumer_keeps_stop_waiters_bounded_and_stops_cleanly(
    session_factory: async_sessionmaker,
    fast_loop: str,
) -> None:
    """Repeated real poll and reconciliation timeouts do not retain tasks."""

    class CountingConsumer(SignalConsumer):
        polls = 0
        reconciliations = 0

        async def _tick(self) -> None:
            await super()._tick()
            self.polls += 1

        async def reconcile_graph_liveness_once(self):
            result = await super().reconcile_graph_liveness_once()
            self.reconciliations += 1
            return result

    async def graph_runner(_run_id: str) -> None:
        return None

    consumer = CountingConsumer(
        session_factory,
        ServiceFactory(RecordingWorkflowService()),
        poll_interval=0.001 if fast_loop == "poll" else 60,
        graph_reconcile_interval=0.001 if fast_loop == "reconcile" else 60,
        graph_runner=graph_runner,
    )

    def stop_waiters() -> list[asyncio.Task[Any]]:
        waiters = []
        for task in asyncio.all_tasks():
            coroutine = task.get_coro()
            frame = getattr(coroutine, "cr_frame", None)
            if (
                getattr(coroutine, "__qualname__", "") == "Event.wait"
                and frame is not None
                and frame.f_locals.get("self") is consumer._stop_event
            ):
                waiters.append(task)
        return waiters

    await consumer.start()
    try:
        async with asyncio.timeout(5):
            while (consumer.polls if fast_loop == "poll" else consumer.reconciliations) < 5:
                await asyncio.sleep(0.005)
        assert len(stop_waiters()) <= 2
    finally:
        await consumer.stop()
    await asyncio.sleep(0)
    assert not stop_waiters()


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


async def _insert_signal_event(
    session_factory: async_sessionmaker,
    run_id: str,
    signal_type: WorkflowSignal,
    payload: dict | None = None,
) -> int:
    """Insert a SignalEnqueued event into events_v2, return the event position."""
    from orchestrator.db import SqliteEventStore
    from orchestrator.workflow import SignalEnqueued

    async with session_factory() as session:
        store = SqliteEventStore(session)
        event = SignalEnqueued(
            run_id=run_id,
            event_type="signal_enqueued",
            signal_type=signal_type.value,
            payload=payload,
        )
        stored = await store.append([event])
        await session.commit()
        return stored[0].position


async def _get_processed_positions(session_factory: async_sessionmaker, run_id: str) -> set[int]:
    """Return the set of enqueued_positions that have been processed."""
    async with session_factory() as session:
        result = await session.execute(
            select(EventV2Model.payload).where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "signal_processed",
            )
        )
        rows = list(result.scalars())
    positions = set()
    for p in rows:
        data = json.loads(p)
        pos = data.get("enqueued_position")
        if isinstance(pos, int):
            positions.add(pos)
    return positions


async def _get_processed_payloads(session_factory: async_sessionmaker, run_id: str) -> list[dict]:
    """Return SignalProcessed payloads for a run in append order."""
    async with session_factory() as session:
        result = await session.execute(
            select(EventV2Model.payload)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "signal_processed",
            )
            .order_by(EventV2Model.position)
        )
        rows = list(result.scalars())
    return [json.loads(row) for row in rows]


def _graph_event(
    run_id: str,
    event_type: str,
    payload: dict[str, Any],
    position: int = -1,
) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{position}",
        run_id=run_id,
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=payload,
    )


@pytest.mark.asyncio
async def test_missing_run_signal_is_marked_processed(session_factory) -> None:
    """Signals for deleted runs are stale and should not redeliver forever."""

    class MissingRunService(RecordingWorkflowService):
        async def get_run(self, run_id: str) -> ServiceRun:
            self._record("get_run", run_id)
            raise RunNotFoundError(run_id)

    service = MissingRunService()
    consumer = _consumer(session_factory, service)
    pos = await _insert_signal_event(session_factory, "deleted-run", WorkflowSignal.CANCEL)

    await consumer._process_run("deleted-run")

    processed = await _get_processed_positions(session_factory, "deleted-run")
    assert pos in processed
    assert _calls(service, "get_run") == [(("deleted-run",), {})]
    assert _calls(service, "apply_cancel_run") == []


@pytest.mark.asyncio
async def test_orphaned_signal_processed_marker_is_exported_to_jsonl(tmp_path: Path) -> None:
    """Signals for removed runs export their SignalProcessed marker through the outbox."""
    db_path = tmp_path / "orchestrator.db"
    engine = create_engine(db_path)
    await init_db(engine)
    factory = create_session_factory(engine)
    try:

        class MissingRunService(RecordingWorkflowService):
            async def get_run(self, run_id: str) -> ServiceRun:
                raise RunNotFoundError(run_id)

        service = MissingRunService()
        consumer = _consumer(factory, service)
        pos = await _insert_signal_event(factory, "run-1", WorkflowSignal.CANCEL)

        await consumer._process_run("run-1")

        journal_path = tmp_path / ".orchestrator" / "state" / "history.jsonl"
        records = [json.loads(line) for line in journal_path.read_text().splitlines()]
        assert len(records) == 1
        assert records[0]["position"] == pos + 1
        assert records[0]["aggregate_id"] == "run-1"
        assert records[0]["event_type"] == "signal_processed"
        assert records[0]["payload"]["enqueued_position"] == pos
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_graph_run_appends_graph_cancel_before_run_row_failure(
    session_factory,
) -> None:
    run_id = "graph-cancel-run"
    service = RecordingWorkflowService()
    consumer = _consumer(session_factory, service)
    consumer._active_graph_runs.add(run_id)
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _graph_event(
                    run_id,
                    "run_lifecycle_changed",
                    {
                        "command_type": "start",
                        "from_state": "queued",
                        "to_state": "active",
                        "trigger": "start_command_accepted",
                    },
                ),
                _graph_event(
                    run_id,
                    "node_created",
                    {"node_id": "worker-1", "kind": "worker", "state": "running"},
                ),
                _graph_event(
                    run_id,
                    "lease_granted",
                    {
                        "node_id": "worker-1",
                        "lease_id": "lease-1",
                        "generation": 1,
                        "execution_id": "exec-1",
                    },
                ),
            ],
        )
        await session.commit()
    pos = await _insert_signal_event(
        session_factory,
        run_id,
        WorkflowSignal.CANCEL,
        {"reason": "user_cancel"},
    )

    await consumer._process_run(run_id)

    assert run_id not in consumer._active_graph_runs
    assert _calls(service, "apply_cancel_run") == []
    async with session_factory() as session:
        events = await GraphEventStore(session).read_run(run_id)
    event_types = [event.event_type for event in events]
    assert event_types[-4:] == [
        "run_lifecycle_changed",
        "lease_revoked",
        "node_state_changed",
        "run_lifecycle_changed",
    ]
    assert events[-4].payload["to_state"] == "cancelling"
    assert events[-3].payload == {
        "node_id": "worker-1",
        "lease_id": "lease-1",
        "trigger": "cancel_command_accepted",
        "reason": "run_cancelled",
        "generation": 1,
        "execution_id": "exec-1",
    }
    assert events[-2].payload == {
        "node_id": "worker-1",
        "new_state": "cancelled",
        "trigger": "run_cancelled",
        "reason": "run_cancelled",
    }
    assert events[-1].payload["to_state"] == "cancelled"
    processed = await _get_processed_positions(session_factory, run_id)
    assert pos in processed


@pytest.mark.asyncio
async def test_cancel_graph_run_blocks_stop_when_projection_checkpoint_is_unavailable(
    session_factory,
) -> None:
    run_id = "graph-cancel-unavailable-projection"
    service = RecordingWorkflowService()
    consumer = _consumer(session_factory, service)
    events = [
        _graph_event(
            run_id,
            "run_lifecycle_changed",
            {
                "command_type": "start",
                "from_state": "queued",
                "to_state": "active",
                "trigger": "start_command_accepted",
            },
            position=0,
        )
    ]
    events.extend(
        _graph_event(
            run_id,
            "node_created",
            {
                "node_id": f"completed-artifact-{index}",
                "kind": "artifact",
                "role": "evidence",
                "state": "completed",
            },
            position=index,
        )
        for index in range(1, 130)
    )
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.execute(
            delete(GraphProjectionSnapshotModel).where(
                GraphProjectionSnapshotModel.run_id == run_id
            )
        )
        await session.execute(
            delete(GraphProjectionCheckpointModel).where(
                GraphProjectionCheckpointModel.run_id == run_id
            )
        )
        await session.commit()
    pos = await _insert_signal_event(
        session_factory,
        run_id,
        WorkflowSignal.CANCEL,
        {"reason": "user_cancel"},
    )

    await consumer._process_run(run_id)

    assert _calls(service, "apply_cancel_run") == []
    processed = await _get_processed_positions(session_factory, run_id)
    assert pos in processed
    async with session_factory() as session:
        graph_events = await GraphEventStore(session).read_run(run_id)
        view = await read_graph_lifecycle_view(session, run_id)
    assert graph_events[-1].event_type == "node_created"
    assert view.status == "stopping"
    assert view.pending_stop is True
    assert "read model unavailable" in (view.last_error or "")


@pytest.mark.parametrize("checkpoint_state", ["missing", "stale"])
@pytest.mark.asyncio
async def test_resume_graph_run_rebuilds_runtime_checkpoint_independently_of_public_snapshot(
    session_factory,
    checkpoint_state: str,
) -> None:
    run_id = "graph-resume-missing-runtime-checkpoint"
    service = RecordingWorkflowService()
    service.run.status = "paused"

    async def graph_runner(_received_run_id: str) -> None:
        return

    consumer = SignalConsumer(
        session_factory,
        ServiceFactory(service),
        graph_runner=graph_runner,
    )
    events = [
        _graph_event(
            run_id,
            "run_lifecycle_changed",
            {
                "command_type": "start",
                "from_state": "queued",
                "to_state": "active",
                "trigger": "start_command_accepted",
            },
            position=0,
        )
    ]
    events.extend(
        _graph_event(
            run_id,
            "node_created",
            {
                "node_id": f"completed-artifact-{index}",
                "kind": "artifact",
                "role": "evidence",
                "state": "completed",
            },
            position=index,
        )
        for index in range(1, 130)
    )
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        public_snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert public_snapshot is not None
        public_position = public_snapshot.position
        runtime_checkpoint = await session.get(GraphProjectionCheckpointModel, run_id)
        assert runtime_checkpoint is not None
        if checkpoint_state == "missing":
            await session.execute(
                delete(GraphProjectionCheckpointModel).where(
                    GraphProjectionCheckpointModel.run_id == run_id
                )
            )
        else:
            runtime_checkpoint.position -= 1
        await session.commit()

    pos = await _insert_signal_event(
        session_factory,
        run_id,
        WorkflowSignal.RESUME,
        {"resume_strategy": "continue"},
    )

    await consumer._process_run(run_id)

    assert _calls(service, "apply_resume_run") == []
    assert pos in await _get_processed_positions(session_factory, run_id)
    async with session_factory() as session:
        runtime_checkpoint = await session.get(GraphProjectionCheckpointModel, run_id)
        public_snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
    assert runtime_checkpoint is not None
    assert runtime_checkpoint.position == len(events)
    assert public_snapshot is not None
    assert public_snapshot.position == public_position


@pytest.mark.asyncio
async def test_find_pending_run_ids_excludes_processed(session_factory) -> None:
    """Only run_ids with unprocessed SignalEnqueued events are returned."""
    from orchestrator.db import SqliteEventStore
    from orchestrator.workflow import SignalProcessed

    # Insert a raw signal event for "run-new"
    await _insert_signal_event(session_factory, "run-new", WorkflowSignal.PAUSE, {"reason": "x"})

    # Insert and immediately process a signal for "run-processed"
    pos_done = await _insert_signal_event(
        session_factory, "run-processed", WorkflowSignal.PAUSE, {"reason": "y"}
    )
    async with session_factory() as session:
        store = SqliteEventStore(session)
        await store.append(
            [
                SignalProcessed(
                    run_id="run-processed",
                    event_type="signal_processed",
                    enqueued_position=pos_done,
                )
            ]
        )
        await session.commit()

    run_ids = await _consumer(session_factory)._find_pending_run_ids()

    assert "run-new" in run_ids
    assert "run-processed" not in run_ids


def test_runtime_observation_timestamp_is_not_semantic_progress() -> None:
    common = {
        "runner_type": "codex_server",
        "state": "exact_identity_available",
        "pid": 123,
        "reason": "runner identity observed",
    }
    first = runtime_observation_progress_facts(
        "exec-1",
        {**common, "timestamp": "2026-09-22T12:00:00+00:00"},
    )
    later = runtime_observation_progress_facts(
        "exec-1",
        {**common, "timestamp": "2026-09-22T12:01:00+00:00"},
    )

    assert first == later
