"""Final-audit source refusal retains exact ownership until it is settled."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, text

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import (
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.git import PreparedSnapshot, prepare_snapshot, publish_snapshot
from orchestrator.graph import (
    cache_authority_binding,
    execution_attempts_view,
    leases_view,
    node_payload_view,
    output_record_payloads_view,
    task_region_snapshot_authority_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    RunnerOwnedProcessRegistry,
    seed_run,
)
from orchestrator.graph_runtime.dispatch import (
    _authority_cache_policy,
    _authority_file_state_policy,
    _capture_runner_boundary,
)
from orchestrator.graph_runtime.errors import (
    FinalAuditSettlementError,
    FinalAuditSnapshotDriftError,
)
from orchestrator.graph_runtime.process_ownership import (
    ExecutionCancellation,
    read_runner_process_identity,
)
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
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    member_delivery_payload,
    rejections,
    unit_routine,
)
from tests.unit.test_graph_final_audit_recovery import _add_check_audit

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def test_unknown_audit_lease_keeps_registry_and_worktree_lock_owned(
    tmp_path: Path,
) -> None:
    """An unprovable disposition cannot let queued work enter the checkout."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "audit-unknown-lease-owner"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    await seed_run(sessions, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    scheduled = await controller.handle_command(
        run_id, started.projection_position, "schedule_tick", {"max_grants": 1}
    )
    item = next(row for row in scheduled.outbox_items if row.kind == "agent_dispatch")
    registry = RunnerOwnedProcessRegistry()
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": SubmitAgent()}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    context = replace(await executor._build_dispatch_context(item), lease_id="unknown-audit-lease")
    cancellation = ExecutionCancellation()
    registry.reserve(run_id, context.execution_id, cancellation)

    async def settle() -> None:
        async with executor._owned_worktree_execution(context, cancellation):
            await executor._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                executor._settle_final_audit_source_failure(
                    context, FinalAuditSnapshotDriftError("source changed")
                ),
            )

    task = asyncio.create_task(settle())
    registry.register(context.execution_id, task, cancellation)
    task.add_done_callback(lambda completed: registry.unregister(context.execution_id, completed))
    try:
        with pytest.raises(FinalAuditSettlementError, match="no matching durable lease"):
            await task
        await asyncio.sleep(0)
        assert registry.has_run_owners(run_id)
        assert executor._worktree_execution_lock.locked()
        async with sessions() as session:
            events = await create_wired_event_store_v2(session).get_stream(run_id)
        assert any(
            event.event_type == "agent_error"
            and "no matching durable lease" in json.loads(event.payload)["error_message"]
            for event in events
        )
    finally:
        await engine.dispose()


class _RedeliveryIds:
    def __init__(self) -> None:
        self.number = 0

    def next_id(self, prefix: str = "") -> str:
        self.number += 1
        return f"{prefix}-redelivery-{self.number}"


class _NeverStartedAudit(SubmitAgent):
    def __init__(self) -> None:
        self.started = False

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.started = True
        raise AssertionError("redelivered audit must not start")


class _AuditStartProbe(SubmitAgent):
    def __init__(self) -> None:
        self.started = False

    async def execute(self, *args: Any, **kwargs: Any) -> ExecutionResult:
        self.started = True
        return ExecutionResult(success=False, error="controlled audit exit")


async def _exercise_audit_global_latest_after_checkout_wait(
    tmp_path: Path, accept_second: bool
) -> None:
    """A still-accepted old region cannot authorize an audit of a newer snapshot."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    first = prepare_snapshot(repo, "first accepted", snapshot_id="snapshot-first")
    second = prepare_snapshot(repo, "second accepted", snapshot_id="snapshot-second")
    publish_snapshot(repo, first)
    publish_snapshot(repo, second)
    assert first.id != second.id and first.ref != second.ref
    assert first.tree_sha == second.tree_sha

    run_id = "audit-global-latest"
    routine = unit_routine(steps=2, checks=("lint",))
    run = UnitRun(routine, run_id=run_id, task_units=False).start()
    worker_a, verifier_a = "worker-s-01-t-01", "verifier-s-01-t-01"
    worker_b, verifier_b = "worker-s-02-t-02", "verifier-s-02-t-02"
    check_a = "check-s-01-t-01-auto_verify-lint"

    def submit_worker(node_id: str, snapshot: PreparedSnapshot, sequence: int) -> None:
        lease = run.leases.pop(node_id)
        payload = member_delivery_payload(
            run.projection,
            node_id,
            lease,
            verdict="pass",
            sequence=sequence,
            observed_graph_position=len(run.events) - 1,
        )
        state = payload["payload"]["output_records"][1]
        state["snapshot_id"] = snapshot.id
        state["git"] = {
            "ref": snapshot.ref,
            "commit_sha": snapshot.commit_sha,
            "tree_sha": snapshot.tree_sha,
        }
        assert not rejections(run.command("submit_callback", payload))

    assert worker_a in run.tick(base_snapshot_id="baseline")
    submit_worker(worker_a, first, 1)
    assert {verifier_a, check_a} <= set(run.tick(base_snapshot_id="baseline"))
    assert not rejections(run.deliver(verifier_a))
    assert not rejections(run.deliver(check_a))
    assert worker_b in run.tick(base_snapshot_id="baseline")
    submit_worker(worker_b, second, 2)
    assert verifier_b in run.tick(base_snapshot_id="baseline")
    second_lease = run.leases[verifier_b]

    check_id = next(
        record_id
        for record_id, record in output_record_payloads_view(run.projection).items()
        if record.producer_node_id == check_a and record.record_type == "check_result"
    )
    _add_check_audit(run, "audit", [("dynamic_feature_acceptance", check_id)])
    scheduled = run.command(
        "schedule_tick", {"max_grants": 10, "lease_seconds": 600, "base_snapshot_id": "baseline"}
    )
    audit_lease = next(
        event.payload
        for event in scheduled.events
        if event.event_type == "lease_granted" and event.payload["node_id"] == "audit"
    )
    assert audit_lease["base_snapshot_id"] == first.id

    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    await _create_graph_run(sessions, routine, run_id=run_id, repo=repo)
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, run.events)
        await session.commit()
    controller = GraphController(sessions, FixedClock(), _RedeliveryIds(), auto_dispatch=False)
    projection = await controller.read_projection(run_id)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"verifier": GradingAgent("pass")}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    context = GraphDispatchContext(
        run_id=run_id,
        node_id="audit",
        node_kind="verifier",
        node_role="verifier",
        node_payload=node_payload_view(projection, "audit") or {},
        requirements=[],
        worktree_path=str(repo),
        lease_id=str(audit_lease["lease_id"]),
        lease_generation=int(audit_lease["generation"]),
        execution_id=str(audit_lease["execution_id"]),
        base_snapshot_id=first.id,
        dispatch_event_id="audit-dispatch",
        graph_projection=projection,
        cache_authority_hash=cache_authority_binding(projection).hash,
    )
    runner = _AuditStartProbe()
    task: asyncio.Task[None] | None = None
    owns_lock = False
    try:
        await executor._worktree_execution_lock.acquire()
        owns_lock = True
        task = asyncio.create_task(executor._run_agent_serialized(context, runner))
        await asyncio.sleep(0)
        assert not task.done() and not runner.started
        if accept_second:
            position = await controller.current_position(run_id)
            payload = member_delivery_payload(
                projection,
                verifier_b,
                second_lease,
                verdict="pass",
                sequence=3,
                observed_graph_position=position,
            )
            result = await controller.handle_command(run_id, position, "submit_callback", payload)
            assert not [
                event
                for event in result.events
                if event.event_type in {"command_rejected", "callback_rejected_conflict"}
            ]
        current = await controller.read_projection(run_id)
        authorities = task_region_snapshot_authority_view(current)
        region_a = str((node_payload_view(current, worker_a) or {})["task_region_id"])
        region_b = str((node_payload_view(current, worker_b) or {})["task_region_id"])
        assert region_a != region_b
        first_accepted = authorities[region_a].accepted_snapshot
        second_accepted = authorities[region_b].accepted_snapshot
        assert first_accepted is not None and first_accepted.snapshot_id == first.id
        if accept_second:
            assert second_accepted is not None and second_accepted.snapshot_id == second.id
        else:
            assert second_accepted is None
        accepted = [
            item.accepted_snapshot for item in authorities.values() if item.accepted_snapshot
        ]
        latest = max(accepted, key=lambda item: (item.position, item.candidate_id))
        assert latest.snapshot_id == (second.id if accept_second else first.id)
        assert leases_view(current)[context.lease_id].state == "active"
        executor._worktree_execution_lock.release()
        owns_lock = False
        await asyncio.wait_for(task, 20)
        if accept_second:
            assert not runner.started
            after = await controller.read_projection(run_id)
            assert leases_view(after)[context.lease_id].state == "revoked"
            assert any(
                event.event_type == "node_state_changed"
                and event.payload.get("node_id") == "audit"
                and "final_audit_snapshot_unavailable: the latest accepted snapshot changed"
                in str(event.payload.get("reason"))
                for event in await _events(sessions, run_id)
            )
        else:
            assert runner.started
    finally:
        if owns_lock:
            executor._worktree_execution_lock.release()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_final_audit_starts_when_latest_snapshot_remains_current(tmp_path: Path) -> None:
    await _exercise_audit_global_latest_after_checkout_wait(tmp_path, accept_second=False)


async def test_final_audit_rejects_newer_snapshot_after_checkout_wait(tmp_path: Path) -> None:
    await _exercise_audit_global_latest_after_checkout_wait(tmp_path, accept_second=True)


class _QueuedSibling(SubmitAgent):
    def __init__(self, controller: GraphController, run_id: str) -> None:
        self.controller = controller
        self.run_id = run_id
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.observed_attempt: str | None = None
        self.observed_lease: str | None = None
        self.observed_source: bytes | None = None

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> ExecutionResult:
        projection = await self.controller.read_projection(self.run_id)
        self.observed_attempt = execution_attempts_view(projection)["audit-execution"].state
        self.observed_lease = leases_view(projection)["audit-lease"].state
        self.observed_source = (Path(context.working_dir) / "README.md").read_bytes()
        self.started.set()
        await self.release.wait()
        return ExecutionResult(success=False, error="controlled sibling exit")


async def _exercise_managed_redelivery(
    tmp_path: Path, *, observed_process: bool, cancel_before_checkout: bool = False
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")

    def busy_timeout(connection: Any, _record: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", busy_timeout)
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "audit-managed-redelivery"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    seed = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {
                "node_id": "audit",
                "kind": "verifier",
                "role": "verifier",
                "semantic_stage": "final_audit",
                "state": "planned",
            },
        ),
        _graph_event(
            run_id,
            3,
            "lease_granted",
            {
                "lease_id": "audit-lease",
                "node_id": "audit",
                "generation": 1,
                "execution_id": "audit-execution",
                "base_snapshot_id": "accepted-snapshot",
                "expires_at": "2027-01-01T00:00:00+00:00",
            },
        ),
        _graph_event(
            run_id,
            4,
            "node_state_changed",
            {"node_id": "audit", "new_state": "leased", "trigger": "test_seed"},
        ),
        _graph_event(
            run_id,
            5,
            "node_created",
            {"node_id": "sibling", "kind": "worker", "role": "implementer", "state": "planned"},
        ),
        _graph_event(
            run_id,
            6,
            "lease_granted",
            {
                "lease_id": "sibling-lease",
                "node_id": "sibling",
                "generation": 1,
                "execution_id": "sibling-execution",
                "base_snapshot_id": "accepted-snapshot",
                "expires_at": "2027-01-01T00:00:00+00:00",
            },
        ),
        _graph_event(
            run_id,
            7,
            "node_state_changed",
            {"node_id": "sibling", "new_state": "leased", "trigger": "test_seed"},
        ),
    ]
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, seed)
        await session.commit()
    clock = FixedClock()
    controller = GraphController(sessions, clock, _RedeliveryIds(), auto_dispatch=False)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.5)
    audit_runner = _NeverStartedAudit()
    sibling_runner = _QueuedSibling(controller, run_id)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("pass")}, []),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    projection = await controller.read_projection(run_id)
    authority = cache_authority_binding(projection).hash
    audit = GraphDispatchContext(
        run_id=run_id,
        node_id="audit",
        node_kind="verifier",
        node_role="verifier",
        node_payload={"kind": "verifier", "role": "verifier", "semantic_stage": "final_audit"},
        requirements=[],
        worktree_path=str(repo),
        lease_id="audit-lease",
        lease_generation=1,
        execution_id="audit-execution",
        base_snapshot_id="accepted-snapshot",
        dispatch_event_id="seeded-audit",
        graph_projection=projection,
        cache_authority_hash=authority,
    )
    sibling = GraphDispatchContext(
        run_id=run_id,
        node_id="sibling",
        node_kind="worker",
        node_role="implementer",
        node_payload={
            "node_id": "sibling",
            "kind": "worker",
            "role": "implementer",
            "objective": "Record when the sibling enters the checkout",
            "access_mode": "write",
            "effect_contract": "effectful_write",
            "acceptance": ["recorded the checkout state"],
        },
        requirements=[],
        worktree_path=str(repo),
        lease_id="sibling-lease",
        lease_generation=1,
        execution_id="sibling-execution",
        base_snapshot_id="accepted-snapshot",
        dispatch_event_id="seeded-sibling",
        graph_projection=projection,
        cache_authority_hash=authority,
    )
    baseline = await executor._run_worktree_boundary(
        _capture_runner_boundary,
        repo,
        _authority_file_state_policy(audit),
        _authority_cache_policy(audit),
        "baseline",
        snapshot_id="audit-baseline",
    )
    await executor._record_runner_baseline(audit, baseline)
    await executor._run_worktree_boundary(publish_snapshot, repo, baseline.snapshot)
    baseline_source = (repo / "README.md").read_bytes()
    (repo / "README.md").write_bytes(baseline_source + b"unrecovered audit change\n")
    previous = await asyncio.create_subprocess_exec("/bin/sleep", "60", start_new_session=True)
    audit_task: asyncio.Task[None] | None = None
    sibling_task: asyncio.Task[None] | None = None
    writer = sessions()
    writer_locked = False
    test_holds_checkout = False
    try:
        if observed_process:
            identity = read_runner_process_identity(previous.pid)
            assert identity is not None
            await executor._record_runner_runtime_observation(
                audit,
                runner_type="codex_server",
                capability_mode="host_process",
                identity=identity,
                state="exact_identity_available",
                reason="controlled prior process",
            )
            if not cancel_before_checkout:
                await writer.execute(text("BEGIN IMMEDIATE"))
                writer_locked = True
        if cancel_before_checkout:
            await executor._worktree_execution_lock.acquire()
            test_holds_checkout = True
        audit_cancellation = ExecutionCancellation(runner_cancel=audit_runner.cancel)
        registry.reserve(run_id, audit.execution_id, audit_cancellation)
        audit_task = asyncio.create_task(
            executor._run_agent_serialized(audit, audit_runner, audit_cancellation)
        )
        registry.register(audit.execution_id, audit_task, audit_cancellation)
        audit_task.add_done_callback(lambda done: registry.unregister(audit.execution_id, done))

        if cancel_before_checkout:
            await asyncio.sleep(0.1)
            assert not audit_task.done()
            audit_task.cancel()
            await asyncio.sleep(0.1)
            assert not audit_task.done()
            assert registry.has_run_owners(run_id)
            projection = await controller.read_projection(run_id)
            assert leases_view(projection)["audit-lease"].state == "active"
            executor._worktree_execution_lock.release()
            test_holds_checkout = False

        if observed_process and cancel_before_checkout:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(audit_task), 30)
            await asyncio.wait_for(previous.wait(), 10)
            await asyncio.sleep(0)
            after = await controller.read_projection(run_id)
            assert leases_view(after)["audit-lease"].state == "revoked"
            assert execution_attempts_view(after)["audit-execution"].state == "recovered"
            assert not registry.has_run_owners(run_id)
            assert not executor._worktree_execution_lock.locked()
            assert (repo / "README.md").read_bytes() == baseline_source
        elif not observed_process:
            with pytest.raises(FinalAuditSettlementError, match="quiescence"):
                await asyncio.wait_for(asyncio.shield(audit_task), 25)
            await asyncio.sleep(0)
            after = await controller.read_projection(run_id)
            assert leases_view(after)["audit-lease"].state == "active"
            assert execution_attempts_view(after)["audit-execution"].state == "baseline_captured"
            assert previous.returncode is None
            assert registry.has_run_owners(run_id)
            assert executor._worktree_execution_lock.locked()
            assert not any(
                item.event_type == "runner_recovery_requested"
                for item in await _events(sessions, run_id)
            )
            async with sessions() as session:
                events = await create_wired_event_store_v2(session).get_stream(run_id)
            assert any(
                item.event_type == "agent_error" and "quiescence" in str(item.payload)
                for item in events
            )
        else:
            await asyncio.wait_for(previous.wait(), 10)
            assert executor._worktree_execution_lock.locked()
            sibling_cancellation = ExecutionCancellation(runner_cancel=sibling_runner.cancel)
            registry.reserve(run_id, sibling.execution_id, sibling_cancellation)
            sibling_task = asyncio.create_task(
                executor._run_agent_serialized(sibling, sibling_runner, sibling_cancellation)
            )
            registry.register(sibling.execution_id, sibling_task, sibling_cancellation)
            sibling_task.add_done_callback(
                lambda done: registry.unregister(sibling.execution_id, done)
            )
            await asyncio.sleep(0.25)
            audit_task.cancel()
            audit_task.cancel()
            await asyncio.sleep(0.1)
            before = await controller.read_projection(run_id)
            assert leases_view(before)["audit-lease"].state == "active"
            assert leases_view(before)["sibling-lease"].state == "active"
            assert registry.has_run_owners(run_id)
            assert executor._worktree_execution_lock.locked()
            assert not sibling_runner.started.is_set()
            await writer.rollback()
            writer_locked = False
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(audit_task), 30)
            await asyncio.wait_for(sibling_runner.started.wait(), 20)
            assert sibling_runner.observed_attempt == "recovered"
            assert sibling_runner.observed_lease == "revoked"
            assert sibling_runner.observed_source == baseline_source
            events = await _events(sessions, run_id)
            assert any(item.event_type == "runner_recovery_completed" for item in events)
        assert not audit_runner.started
    finally:
        if test_holds_checkout:
            executor._worktree_execution_lock.release()
        if writer_locked:
            await writer.rollback()
        await writer.close()
        sibling_runner.release.set()
        for task in (audit_task, sibling_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (audit_task, sibling_task) if task is not None),
            return_exceptions=True,
        )
        if previous.returncode is None:
            previous.terminate()
            await previous.wait()
        await engine.dispose()


async def test_redelivered_audit_without_process_evidence_remains_owned(tmp_path: Path) -> None:
    await _exercise_managed_redelivery(tmp_path, observed_process=False)


async def test_queued_runner_waits_for_redelivered_audit_recovery(tmp_path: Path) -> None:
    await _exercise_managed_redelivery(tmp_path, observed_process=True)


async def test_cancelled_redelivery_waits_for_checkout_before_settling(tmp_path: Path) -> None:
    await _exercise_managed_redelivery(
        tmp_path, observed_process=False, cancel_before_checkout=True
    )


async def test_cancelled_redelivery_settles_observed_process_after_checkout(tmp_path: Path) -> None:
    await _exercise_managed_redelivery(tmp_path, observed_process=True, cancel_before_checkout=True)


class _FailingWorker(SubmitAgent):
    def __init__(self, *, no_callback: bool = False) -> None:
        self.modified = asyncio.Event()
        self.fail = asyncio.Event()
        self.no_callback = no_callback

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> ExecutionResult:
        (Path(context.working_dir) / "README.md").write_text("unaccepted writer change\n")
        self.modified.set()
        await self.fail.wait()
        if self.no_callback:
            return ExecutionResult(success=True)
        return ExecutionResult(success=False, error="controlled worker failure")


class _ReadingWorker(SubmitAgent):
    def __init__(self, controller: GraphController, run_id: str, first_execution: str) -> None:
        self.controller = controller
        self.run_id = run_id
        self.first_execution = first_execution
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.observed_state: str | None = None
        self.observed_source: str | None = None

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> ExecutionResult:
        projection = await self.controller.read_projection(self.run_id)
        self.observed_state = execution_attempts_view(projection)[self.first_execution].state
        self.observed_source = (Path(context.working_dir) / "README.md").read_text()
        self.started.set()
        await self.release.wait()
        return ExecutionResult(success=False, error="controlled sibling exit")


class _TwoWorkerFactory:
    def __init__(self, first: _FailingWorker, sibling: _ReadingWorker) -> None:
        self.first = first
        self.sibling = sibling

    def create_runner(self, context: GraphDispatchContext) -> Any:
        return self.first if context.node_id == "first-worker" else self.sibling


async def _exercise_queued_worker_recovery(tmp_path: Path, *, no_callback: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    original = (repo / "README.md").read_text()
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "ordinary-failure-with-granted-sibling"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=repo)
    async with sessions() as session:
        await seed_default_agents(session)
    worker = {
        "kind": "worker",
        "role": "implementer",
        "state": "planned",
        "objective": "perform isolated work",
        "access_mode": "write",
        "effect_contract": "effectful_write",
        "acceptance": ["work is complete"],
    }
    seed = [
        _graph_event(run_id, 1, "run_lifecycle_changed", {"to_state": "active"}),
        _graph_event(
            run_id,
            2,
            "node_created",
            {
                **worker,
                "node_id": "first-worker",
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["README.md"]}],
            },
        ),
        _graph_event(
            run_id,
            3,
            "node_created",
            {
                **worker,
                "node_id": "sibling",
                "resource_claims": [
                    {"mode": "write", "scope": "repo", "paths": ["sibling-output"]}
                ],
            },
        ),
    ]
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, seed)
        await session.commit()
    clock = FixedClock()
    controller = GraphController(sessions, clock, _RedeliveryIds(), auto_dispatch=False)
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
    assert set(items) == {"first-worker", "sibling"}
    first_execution = str(items["first-worker"].payload["execution_id"])
    first = _FailingWorker(no_callback=no_callback)
    sibling = _ReadingWorker(controller, run_id, first_execution)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.5)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        _TwoWorkerFactory(first, sibling),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        process_registry=registry,
    )
    try:
        await executor.dispatch(items["first-worker"])
        await asyncio.wait_for(first.modified.wait(), 15)
        await executor.dispatch(items["sibling"])
        await asyncio.sleep(0.1)
        assert not sibling.started.is_set()
        assert executor._worktree_execution_lock.locked()
        active = leases_view(await controller.read_projection(run_id))
        assert len([lease for lease in active.values() if lease.state == "active"]) == 2
        first.fail.set()
        await asyncio.wait_for(sibling.started.wait(), 25)
        assert sibling.observed_state == "recovered"
        assert sibling.observed_source == original
        sibling.release.set()
        await asyncio.wait_for(executor.wait_for_all(timeout_seconds=15), 20)
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        acknowledged = await dispatcher.dispatch_pending(
            run_id=run_id, allowed_kinds=frozenset({"runner_recovery"})
        )
        assert any(item.payload.get("execution_id") == first_execution for item in acknowledged)
        events = await _events(sessions, run_id)
        assert (
            sum(
                item.event_type == "runner_recovery_completed"
                and item.payload.get("execution_id") == first_execution
                for item in events
            )
            == 1
        )
    finally:
        first.fail.set()
        sibling.release.set()
        try:
            await asyncio.wait_for(executor.wait_for_all(timeout_seconds=15), 20)
        finally:
            await engine.dispose()


async def test_granted_worker_waits_for_failed_worker_recovery(tmp_path: Path) -> None:
    """A queued sibling sees the restored tree after a failed worker."""
    await _exercise_queued_worker_recovery(tmp_path, no_callback=False)


async def test_granted_worker_waits_for_no_callback_recovery(tmp_path: Path) -> None:
    """A clean runner return without a callback still settles before checkout reuse."""
    await _exercise_queued_worker_recovery(tmp_path, no_callback=True)
