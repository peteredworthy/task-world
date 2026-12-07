"""Controller-owned graph tasks must settle before a lifecycle stop applies."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import os
import shlex
import sys
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import ArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import GraphCommandContext, execution_attempts_view, leases_view, run_state
from orchestrator.graph_runtime import (
    GraphCommandResult,
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    GraphRunLifecycleService,
    RunnerOwnedProcessRegistry,
    read_graph_lifecycle_view,
)
from orchestrator.workflow import (
    GraphRunDriver,
    SignalConsumer,
)
from tests.integration.test_graph_check_process_ownership import (
    _live_process,
    _release_child,
    _repository,
    _wait_for_path,
)
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    SequentialIds,
    _create_graph_run,
    _create_service,
    _events,
    _graph_event,
    _routine,
)
from tests.integration.test_graph_startup_recovery import _seed_active_worker_lease

pytestmark = pytest.mark.graph_qualification


class _JoinBarrierController(GraphController):
    """Hold one real join command after its execution has acknowledged start."""

    def __init__(self, *args: Any, entered: asyncio.Event, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.entered = entered

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ) -> GraphCommandResult:
        if command_type == "evaluate_join":
            self.entered.set()
            await asyncio.Future[None]()
        return await super().handle_command(
            run_id, expected_position, command_type, payload, context=context
        )


async def _seed_check(
    sessions: async_sessionmaker[AsyncSession],
    run_id: str,
    snapshot: Any,
    command: str,
) -> None:
    raw_events = [
        ("run_lifecycle_changed", {"to_state": "active"}),
        (
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "region-1",
            },
        ),
        (
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "snapshot_id": snapshot.id,
                "base_snapshot_id": "routine-snapshot",
                "git": {
                    "ref": snapshot.ref,
                    "commit_sha": snapshot.commit_sha,
                    "tree_sha": snapshot.tree_sha,
                },
                "verdict": "captured",
            },
        ),
        (
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "region-1",
                "file_state_record_ids": ["file-state-1"],
                "value": {"summary": "candidate", "file_state_record_ids": ["file-state-1"]},
            },
        ),
        (
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "role": "batch_check",
                "state": "planned",
                "task_region_id": "region-1",
                "base_snapshot_selection": "candidate_under_test",
                "command_definition": {"id": "check-1", "cmd": command, "timeout_seconds": 60},
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "candidate-check",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "candidate-check",
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
                "bound_at_position": 7,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "file-state-check",
                "from_node_id": "worker-1",
                "from_port": "file_state",
                "to_node_id": "check-1",
                "to_port": "file_state",
                "required": True,
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "file-state-check",
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
                "bound_at_position": 9,
            },
        ),
    ]
    async with sessions() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _graph_event(run_id, index, name, payload)
                for index, (name, payload) in enumerate(raw_events, 1)
            ],
        )
        await session.commit()


async def _seed_join(sessions: async_sessionmaker[AsyncSession], run_id: str) -> None:
    async with sessions() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
                _graph_event(
                    run_id,
                    2,
                    "node_created",
                    {"node_id": "join-1", "kind": "join", "role": "fan_out_join", "state": "ready"},
                ),
            ],
        )
        await session.commit()


def _lifecycle(
    sessions: async_sessionmaker[AsyncSession],
    *,
    signal_group: Callable[[int, int], None] | None = None,
    join_entered: asyncio.Event | None = None,
) -> tuple[SignalConsumer, RunnerOwnedProcessRegistry, GraphController]:
    clock, ids = FixedClock(), SequentialIds()
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=20)

    async def active_admission(run_id: str) -> bool:
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
        return view.run_state == "active" and not view.pending_stop

    def runtime_builder(
        sf: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        ids_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: ArtifactStore,
        process_registry: RunnerOwnedProcessRegistry,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        controller = (
            _JoinBarrierController(
                sf, clock_arg, ids_arg, auto_dispatch=False, entered=join_entered
            )
            if join_entered is not None
            else GraphController(sf, clock_arg, ids_arg, auto_dispatch=False)
        )
        executor = GraphDispatchExecutor(
            sf,
            controller,
            AgentFactory({}, []),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
            process_registry=process_registry,
            agent_dispatch_admission=active_admission,
            check_process_group_signaler=signal_group,
        )
        return controller, executor

    driver = GraphRunDriver(
        sessions,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        process_registry=registry,
    )
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=driver.run,
        graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
        graph_execution_quiescer=registry.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_owner_checker=registry.has_run_owners,
        liveness_clock=clock,
    )
    return consumer, registry, GraphController(sessions, clock, ids, auto_dispatch=False)


async def _request_cancel(sessions: async_sessionmaker[AsyncSession], run_id: str) -> None:
    async with sessions() as session:
        await GraphRunLifecycleService(session).cancel_run(run_id, reason="manual_cancel")


@pytest.mark.asyncio
async def test_live_check_cancellation_drains_process_and_checkout_before_lease(
    tmp_path: Path,
) -> None:
    repo, captured = _repository(tmp_path)
    engine = create_engine(tmp_path / "check-lifecycle.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "live-check-cancel"
    marker = tmp_path / "check-child"
    release = tmp_path / "check-release"
    code = (
        "import os,time; from pathlib import Path; "
        f"Path({str(marker)!r}).write_text(str(os.getpid())+'\\n'+os.getcwd()); "
        f"release=Path({str(release)!r});\n"
        "while not release.exists(): time.sleep(.02)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    denial = asyncio.Event()
    allow_signal = False

    def signal_group(pgid: int, sig: int) -> None:
        if sig != 0 and not allow_signal:
            denial.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    consumer, registry, controller = _lifecycle(sessions, signal_group=signal_group)
    processing: asyncio.Task[None] | None = None
    try:
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        await _seed_check(sessions, run_id, captured, command)
        assert await consumer.arm_graph_run(run_id)
        driver_task = consumer._graph_driver_tasks[run_id]
        await _wait_for_path(marker, driver_task)
        pid_text, checkout_text = marker.read_text().splitlines()
        pid = int(pid_text)
        checkout = Path(checkout_text)
        assert _live_process(pid)
        assert checkout.exists()
        assert registry.run_owner_count(run_id) == 1
        projection = await controller.read_projection(run_id)
        lease = next(item for item in leases_view(projection).values() if item.node_id == "check-1")
        assert lease.state == "active"

        await _request_cancel(sessions, run_id)
        processing = asyncio.create_task(consumer._process_run(run_id))
        await asyncio.wait_for(denial.wait(), timeout=10)
        assert not processing.done()
        assert _live_process(pid)
        assert checkout.exists()
        assert registry.has_run_owners(run_id)
        assert (
            leases_view(await controller.read_projection(run_id))[lease.lease_id].state == "active"
        )
        async with sessions() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == "stopping"

        allow_signal = True
        await asyncio.wait_for(processing, timeout=20)
        assert not _live_process(pid)
        assert not checkout.exists()
        assert not registry.has_run_owners(run_id)
        projection = await controller.read_projection(run_id)
        settled = leases_view(projection)[lease.lease_id]
        assert settled.state == "revoked"
        assert settled.execution_id == lease.execution_id
        assert settled.generation == lease.generation
        async with sessions() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == "cancelled"
        events = await _events(sessions, run_id)
        assert (
            sum(
                event.event_type == "agent_dispatch_requested"
                and event.payload.get("node_id") == "check-1"
                for event in events
            )
            == 1
        )
        assert not any(
            event.event_type == "output_record_accepted"
            and event.payload.get("producer_node_id") == "check-1"
            and event.payload.get("record_type") == "check_result"
            for event in events
        )
        revocation = next(
            event.position
            for event in events
            if event.event_type == "lease_revoked"
            and event.payload.get("lease_id") == lease.lease_id
        )
        cancelled = next(
            event.position
            for event in events
            if event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "cancelled"
        )
        assert revocation < cancelled
    finally:
        allow_signal = True
        release.touch()
        if processing is not None and not processing.done():
            processing.cancel()
        if processing is not None:
            await asyncio.gather(processing, return_exceptions=True)
        await asyncio.gather(consumer._quiesce_graph_run(run_id), return_exceptions=True)
        await asyncio.gather(registry.quiesce_run(run_id), return_exceptions=True)
        await _release_child(marker, release)
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_join_cancellation_settles_exact_lease_before_stop(tmp_path: Path) -> None:
    repo, _ = _repository(tmp_path)
    engine = create_engine(tmp_path / "join-lifecycle.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "live-join-cancel"
    entered = asyncio.Event()
    consumer, registry, controller = _lifecycle(sessions, join_entered=entered)
    try:
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        await _seed_join(sessions, run_id)
        assert await consumer.arm_graph_run(run_id)
        await asyncio.wait_for(entered.wait(), timeout=10)
        lease = next(
            item
            for item in leases_view(await controller.read_projection(run_id)).values()
            if item.node_id == "join-1"
        )
        assert lease.state == "active"
        assert registry.run_owner_count(run_id) == 1
        await _request_cancel(sessions, run_id)
        await asyncio.wait_for(consumer._process_run(run_id), timeout=20)
        assert not registry.has_run_owners(run_id)
        settled = leases_view(await controller.read_projection(run_id))[lease.lease_id]
        assert settled.state == "revoked"
        assert settled.execution_id == lease.execution_id
        assert settled.generation == lease.generation
        async with sessions() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == "cancelled"
        events = await _events(sessions, run_id)
        assert not any(
            event.event_type == "node_state_changed"
            and event.payload.get("node_id") == "join-1"
            and event.payload.get("new_state") == "completed"
            for event in events
        )
    finally:
        await asyncio.gather(consumer._quiesce_graph_run(run_id), return_exceptions=True)
        await asyncio.gather(registry.quiesce_run(run_id), return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_ambiguous_claim_without_attempt_does_not_report_quiescence(
    tmp_path: Path,
) -> None:
    """A revoked lease cannot erase an earlier claimed dispatch's unknown owner."""
    repo, _ = _repository(tmp_path)
    engine = create_engine(tmp_path / "ambiguous-cancel.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "ambiguous-cancel"
    consumer, registry, _ = _lifecycle(sessions)
    ids = SequentialIds()
    ids._next = 100_000
    controller = GraphController(sessions, FixedClock(), ids, auto_dispatch=False)
    try:
        await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
        # This helper persists an acknowledged/completed dispatch with neither
        # a managed baseline nor a durable process or stop observation.
        await _seed_active_worker_lease(sessions, run_id=run_id)
        before = await controller.read_projection(run_id)
        assert not execution_attempts_view(before)
        lease = next(item for item in leases_view(before).values() if item.state == "active")
        await _request_cancel(sessions, run_id)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "cancel",
            {"trigger": "cancel_before_restart_quiescence"},
        )
        cancelled = await controller.read_projection(run_id)
        assert run_state(cancelled) == "cancelling"
        assert leases_view(cancelled)[lease.lease_id].state == "revoked"

        await consumer._process_run(run_id)

        after = await controller.read_projection(run_id)
        assert run_state(after) == "cancelling"
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, run_id)
        assert view.status == "stopping"
        assert view.pending_stop
        assert "ownership evidence" in (view.last_error or "")
        assert not execution_attempts_view(after)
        assert leases_view(after)[lease.lease_id].state == "revoked"
        assert not registry.has_run_owners(run_id)
        events = await _events(sessions, run_id)
        assert not any(
            event.event_type in {"agent_died", "runtime_retry_scheduled"} for event in events
        )
        assert (
            sum(
                event.event_type == "lease_revoked"
                and event.payload.get("lease_id") == lease.lease_id
                for event in events
            )
            == 1
        )
    finally:
        await engine.dispose()
