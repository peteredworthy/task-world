"""Real durable runner-recovery dispatch coverage.

This harness deliberately builds the boundary history through the controller,
then drives its durable outbox item through the production executor against a
real Git worktree.  It keeps recovery's at-least-once and shared-worktree lock
properties in the same integration proof.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import threading
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.api import create_app
from orchestrator.config.enums import (
    AgentRunnerType,
    RunStatus,
)
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.git import (
    GitError,
    SelectiveRestoreResult,
    WorktreeError,
    restore_paths,
    snapshot,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    canonical_callback_payload_bytes,
    callback_payload_identity,
    node_states_view,
    EventEnvelope,
    GraphCommandContext,
    boundary_manifest_hash,
    cache_authority_binding,
    execution_attempts_view,
    recovery_proof_hash,
    execution_admission,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    OutboxItem,
    RecoveryCompletionRejectedError,
    RecoveryEventError,
    RecoveryRestoreError,
    StaticGraphAgentFactory,
    recover,
    seed_run,
)
from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.runners import (
    AgentRunnerInfo,
    ExecutionResult,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerRuntimeObservationCapability,
)
from orchestrator.runners.types import (
    AgentMetadataCallback,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    GradeCallback,
    LogLineCallback,
    RunnerExecutionCloseRequest,
    SubmitCallback,
)
from orchestrator.state import Run
from orchestrator.workflow import (
    GraphRunnerCloseDeliveryObserved,
    GraphRunnerRuntimeObserved,
    WorkflowService,
)

pytestmark = pytest.mark.slow


class FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now += timedelta(seconds=seconds)


class SequentialIds:
    def __init__(self) -> None:
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


class PostSubmissionWriterRunner:
    """Joined in-process runner that writes only after staging its submission."""

    def __init__(
        self,
        repo: Path,
        *,
        before_submit: Callable[[Path], object] | None = None,
        after_submit: Callable[[Path], object] | None = None,
    ) -> None:
        self._repo = repo
        self._before_submit = before_submit or (
            lambda path: (path / "README.md").write_text("staged candidate\n")
        )
        self._after_submit = after_submit or self._write_mismatch
        self.close_request_id: str | None = None
        self.submitted = False
        self.returned = False
        self.submission_staged = asyncio.Event()

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="joined-post-submission-writer",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="all writes occur inside the awaited execute call",
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del context, on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self._before_submit(self._repo)
        await on_submit()
        self.submitted = True
        self.submission_staged.set()
        self._after_submit(self._repo)
        self.returned = True
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="joined-post-submission-writer",
            disposition="already_completed",
        )

    async def cancel(self) -> None:
        return

    @staticmethod
    def _write_mismatch(repo: Path) -> None:
        (repo / "README.md").write_text("changed by execution\n")
        (repo / "execution-created.txt").write_text("must be removed\n")


class PostSubmissionWriterFactory:
    def __init__(self, runner: PostSubmissionWriterRunner) -> None:
        self._runner = runner

    def create_runner(self, context: GraphDispatchContext) -> PostSubmissionWriterRunner:
        del context
        return self._runner


class FailOnceCompletionController(GraphController):
    """Real controller that simulates one process death before durable completion."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fail_completion_once = True

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ):
        if command_type == "complete_runner_recovery" and self._fail_completion_once:
            self._fail_completion_once = False
            raise OSError("simulated process death before recovery completion append")
        return await super().handle_command(
            run_id, expected_position, command_type, payload, context=context
        )


class RejectingCompletionController(GraphController):
    """Routes completion through the real controller with conflicting proof data."""

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ):
        if command_type == "complete_runner_recovery" and payload is not None:
            payload = {**payload, "proof_hash": f"sha256:{'0' * 64}"}
        return await super().handle_command(
            run_id, expected_position, command_type, payload, context=context
        )


class WrongBaselineTreeController(GraphController):
    """Real controller that persists a deliberately false baseline tree fact."""

    async def handle_runtime_boundary_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object] | None = None,
        capability: Any = None,
        *,
        context: GraphCommandContext | None = None,
    ):
        if command_type == "record_runner_baseline" and payload is not None:
            payload = dict(payload)
            payload["baseline_tree_sha"] = "a" * 40
            payload["boundary_hash"] = boundary_manifest_hash(
                "a" * 40,
                payload["entries"],
                payload.get("cache_status_evidence", []),
                str(payload["cache_authority_hash"]),
            )
        return await super().handle_runtime_boundary_command(
            run_id, expected_position, command_type, payload, capability, context=context
        )


class FailingGitRecoveryRestorer:
    def __call__(
        self,
        worktree_path: str | Path,
        snapshot_id: str,
        paths: list[str],
        *,
        expected_tree_sha: str | None = None,
    ) -> SelectiveRestoreResult:
        del worktree_path, snapshot_id, paths, expected_tree_sha
        raise GitError("concrete Git recovery failure")


class FailingWorktreeRecoveryRestorer:
    def __call__(
        self,
        worktree_path: str | Path,
        snapshot_id: str,
        paths: list[str],
        *,
        expected_tree_sha: str | None = None,
    ) -> SelectiveRestoreResult:
        del worktree_path, snapshot_id, paths, expected_tree_sha
        raise WorktreeError("concrete worktree recovery failure")


class _RecoveryBoundaryCrash(BaseException):
    """Simulate losing the owner after its recovery request is durable."""


class _CrashBeforeRecoveryRestore:
    def __call__(
        self,
        worktree_path: str | Path,
        snapshot_id: str,
        paths: list[str],
        *,
        expected_tree_sha: str | None = None,
    ) -> SelectiveRestoreResult:
        del worktree_path, snapshot_id, paths, expected_tree_sha
        raise _RecoveryBoundaryCrash("simulated crash before recovery restore")


class DelayedRealRecoveryRestorer:
    """Pause one real Git restore so async-loop and lock behavior is observable."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.started_at: float | None = None

    def __call__(
        self,
        worktree_path: str | Path,
        snapshot_id: str,
        paths: list[str],
        *,
        expected_tree_sha: str | None = None,
    ) -> SelectiveRestoreResult:
        self.started_at = perf_counter()
        self.started.set()
        if not self.release.wait(timeout=5):
            raise TimeoutError("test did not release the delayed real restore")
        try:
            return restore_paths(
                worktree_path,
                snapshot_id,
                paths,
                expected_tree_sha=expected_tree_sha,
            )
        finally:
            self.completed.set()


@dataclass(frozen=True)
class RecoveryFixture:
    controller: GraphController
    repo: Path
    item: OutboxItem
    baseline_snapshot_id: str
    baseline_tree_sha: str
    execution_id: str


@dataclass(frozen=True)
class WitnessedFixture:
    controller: GraphController
    executor: GraphDispatchExecutor
    dispatcher: OutboxDispatcher
    context: GraphDispatchContext
    repo: Path
    execution_id: str
    staged_ref: str


@pytest.fixture
async def recovery_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "runner-recovery.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


async def test_stale_execution_cannot_write_clarification_after_stage_interleaving(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Admission is rechecked under the same write lock as workflow writes."""
    _, session_factory = recovery_db
    run_id = "clarification-authority-race"
    repo = tmp_path / "clarification-repo"
    _init_repo(repo)
    baseline = snapshot(repo, "clarification baseline")
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(session_factory, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    await _command(controller, run_id, "accept_run")
    await _command(controller, run_id, "start")
    scheduled = await _command(
        controller,
        run_id,
        "schedule_tick",
        {"base_snapshot_id": baseline.id, "max_grants": 1, "lease_seconds": 60},
    )
    lease = next(event.payload for event in scheduled.events if event.event_type == "lease_granted")
    identity = {
        "execution_id": str(lease["execution_id"]),
        "node_id": str(lease["node_id"]),
        "lease_id": str(lease["lease_id"]),
        "lease_generation": int(lease["generation"]),
    }
    baseline_entries = [_entry("README.md", "clean", _fingerprint("baseline\n"))]
    await _command(
        controller,
        run_id,
        "record_runner_baseline",
        {
            **identity,
            "baseline_snapshot_id": baseline.id,
            "baseline_snapshot_ref": baseline.ref,
            "baseline_commit_sha": baseline.commit_sha,
            "baseline_tree_sha": baseline.tree_sha,
            "entries": baseline_entries,
            "boundary_hash": boundary_manifest_hash(baseline.tree_sha, baseline_entries),
            "cache_roots": [],
        },
    )
    prechecked = await controller.read_projection(run_id)
    precheck = execution_admission(
        prechecked,
        actor=Actor(kind=ActorKind.AGENT, node_id=identity["node_id"]),
        operation="clarification",
        **identity,
        now=clock.now(),
    )
    assert precheck.outcome == "allowed"

    staged = snapshot(repo, "clarification staged boundary")
    staged_result = await _command(
        controller,
        run_id,
        "stage_runner_submission",
        {
            **identity,
            "base_snapshot_id": baseline.id,
            "observed_graph_position": await controller.current_position(run_id),
            "idempotency_key": "clarification-authority-race-stage",
            "payload": {},
            "is_mutating": False,
            "complete_node": False,
            "new_state": "completed",
            "staged_snapshot_id": staged.id,
            "staged_snapshot_ref": staged.ref,
            "staged_commit_sha": staged.commit_sha,
            "staged_tree_sha": staged.tree_sha,
            "boundary_entries": baseline_entries,
        },
    )
    assert any(event.event_type == "runner_submission_staged" for event in staged_result.events)

    routine = _routine()
    async with session_factory() as session:
        service = WorkflowService(session)
        await service.create_run(
            Run(
                id=run_id,
                repo_name="test",
                status=RunStatus.ACTIVE,
                routine_id=routine.id,
                routine_embedded=routine.model_dump(mode="json"),
            )
        )

    mutation_called = False

    async def mutate_graph(_session: AsyncSession) -> None:
        nonlocal mutation_called
        mutation_called = True

    with pytest.raises(ValueError, match="submission is already staged"):
        await controller.run_agent_mutation_with_admission(
            run_id=run_id,
            **identity,
            operation="clarification",
            mutation=mutate_graph,
        )

    assert mutation_called is False
    async with session_factory() as session:
        service = WorkflowService(session)
        persisted = await service.get_run(run_id)
        # The compatibility workflow row remains draft; graph lifecycle is
        # authoritative for this run and was already active above.
        assert persisted.status == RunStatus.DRAFT
        assert persisted.steps == []
        clarification_events = await GraphEventStore(session).read_clarification_events(run_id)
        assert not [
            event for event in clarification_events if event.event_type.startswith("clarification_")
        ]


@pytest.mark.asyncio
async def test_clarification_admission_samples_deadline_after_sqlite_lock_wait(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """The deadline clock is sampled only after BEGIN IMMEDIATE is acquired."""
    engine, session_factory = recovery_db
    run_id = "clarification-deadline-lock-wait"
    repo = tmp_path / "deadline-repo"
    _init_repo(repo)
    baseline = snapshot(repo, "deadline baseline")
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(session_factory, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    await _command(controller, run_id, "accept_run")
    await _command(controller, run_id, "start")
    scheduled = await _command(
        controller,
        run_id,
        "schedule_tick",
        {"base_snapshot_id": baseline.id, "max_grants": 1, "lease_seconds": 60},
    )
    lease = next(event.payload for event in scheduled.events if event.event_type == "lease_granted")
    identity = {
        "execution_id": str(lease["execution_id"]),
        "node_id": str(lease["node_id"]),
        "lease_id": str(lease["lease_id"]),
        "lease_generation": int(lease["generation"]),
    }
    entries = [_entry("README.md", "clean", _fingerprint("baseline\n"))]
    await _command(
        controller,
        run_id,
        "record_runner_baseline",
        {
            **identity,
            "execution_budget_seconds": 7200,
            "baseline_snapshot_id": baseline.id,
            "baseline_snapshot_ref": baseline.ref,
            "baseline_commit_sha": baseline.commit_sha,
            "baseline_tree_sha": baseline.tree_sha,
            "entries": entries,
            "boundary_hash": boundary_manifest_hash(baseline.tree_sha, entries),
            "cache_roots": [],
        },
    )

    begin_immediate_attempted = threading.Event()

    def observe_begin_immediate(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if statement.upper() == "BEGIN IMMEDIATE":
            begin_immediate_attempted.set()

    event.listen(engine.sync_engine, "before_cursor_execute", observe_begin_immediate)
    lock_connection = sqlite3.connect(tmp_path / "runner-recovery.db", timeout=10)
    lock_connection.execute("BEGIN IMMEDIATE")
    mutation_called = False

    async def record_mutation(session: AsyncSession) -> None:
        nonlocal mutation_called
        mutation_called = True

    async def attempt_clarification_write() -> None:
        await controller.run_agent_mutation_with_admission(
            run_id=run_id,
            **identity,
            operation="clarification",
            mutation=record_mutation,
        )

    try:
        waiting_writer = asyncio.create_task(attempt_clarification_write())
        assert await asyncio.to_thread(begin_immediate_attempted.wait, 5)
        clock.advance(7_201)
        lock_connection.commit()
        with pytest.raises(ValueError, match="pre-submit execution budget exhausted"):
            await waiting_writer
    finally:
        lock_connection.close()
        event.remove(engine.sync_engine, "before_cursor_execute", observe_begin_immediate)

    assert mutation_called is False


@pytest.mark.asyncio
async def test_runner_recovery_outbox_restores_selectively_is_idempotent_and_holds_worktree_lock(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A boundary mismatch restores only its preimages under the shared lock."""
    _, session_factory = recovery_db
    repo = tmp_path / "repo"
    _init_repo(repo)
    baseline = snapshot(repo, "runner recovery baseline")
    controller, lease = await _active_worker_lease(session_factory, baseline.id)
    node_id = str(lease["node_id"])
    lease_id = str(lease["lease_id"])
    execution_id = str(lease["execution_id"])
    lease_generation = int(lease["generation"])
    runner = PostSubmissionWriterRunner(repo)

    shared_lock = asyncio.Lock()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        PostSubmissionWriterFactory(runner),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        worktree_execution_lock=shared_lock,
        runner_recovery_restorer=_CrashBeforeRecoveryRestore(),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    dispatched = await dispatcher.dispatch_pending(
        run_id="runner-recovery", allowed_kinds=frozenset({"agent_dispatch"})
    )
    assert [item.kind for item in dispatched] == ["agent_dispatch"]
    await asyncio.wait_for(runner.submission_staged.wait(), timeout=5)
    with pytest.raises(_RecoveryBoundaryCrash):
        await executor.wait_for_all(timeout_seconds=10)
    assert runner.submitted and runner.returned
    attempt = execution_attempts_view(await controller.read_projection("runner-recovery"))[
        execution_id
    ]
    staged_ref = attempt.staged_snapshot_ref
    execution_baseline_snapshot_id = attempt.baseline_snapshot_id
    execution_baseline_tree_sha = attempt.baseline_tree_sha

    events_before_recovery = await _events(session_factory, "runner-recovery")
    assert [
        event.event_type
        for event in events_before_recovery
        if event.event_type
        in {
            "runner_completion_witnessed",
            "runner_boundary_mismatch",
            "runner_recovery_requested",
        }
    ] == [
        "runner_completion_witnessed",
        "runner_boundary_mismatch",
        "runner_recovery_requested",
    ]
    async with session_factory() as session:
        runtime_rows = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == "runner-recovery",
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
            )
        ).all()
    assert any(
        (payload := json.loads(row.payload)).get("state") == "non_process_exited"
        and payload.get("execution_id") == execution_id
        for row in runtime_rows
    )
    # Simulate a new process after the owner died at the restore boundary.
    # Its new lock is the one shared with the competing checkout user.
    assert shared_lock.locked()
    shared_lock = asyncio.Lock()
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        PostSubmissionWriterFactory(runner),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        worktree_execution_lock=shared_lock,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    close_deliveries = await dispatcher.dispatch_pending(
        run_id="runner-recovery", allowed_kinds=frozenset({"runner_close"})
    )
    assert [item.kind for item in close_deliveries] == ["runner_close"]
    pending = await dispatcher.pending_items(run_id="runner-recovery")
    recovery_item = next(item for item in pending if item.kind == "runner_recovery")
    assert recovery_item.payload["classification"] == "runner_recovery_pending"

    published = await dispatcher.dispatch_pending(
        run_id="runner-recovery", allowed_kinds=frozenset({"snapshot_publish"})
    )
    assert [item.kind for item in published] == ["snapshot_publish", "snapshot_publish"]

    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    competing_observations: list[tuple[str, bool]] = []

    async def competing_worktree_user() -> None:
        async with shared_lock:
            lock_held.set()
            competing_observations.append(
                ((repo / "README.md").read_text(), (repo / "execution-created.txt").exists())
            )
            await release_lock.wait()
            competing_observations.append(
                ((repo / "README.md").read_text(), (repo / "execution-created.txt").exists())
            )

    competing_task = asyncio.create_task(competing_worktree_user())
    await lock_held.wait()
    dispatch_task = asyncio.create_task(dispatcher.dispatch_pending(run_id="runner-recovery"))
    await _wait_for_outbox_dispatching(session_factory, recovery_item.outbox_id)
    assert competing_observations == [
        ("changed by execution\n", True),
    ]
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, "runner-recovery")
    )
    release_lock.set()
    await competing_task
    completed_items = await dispatch_task

    assert [item.kind for item in completed_items] == ["runner_recovery"]
    assert completed_items[0].outbox_id == recovery_item.outbox_id
    pending_cleanups = await dispatcher.pending_items(run_id="runner-recovery")
    # The staged candidate remains durable and inspectable after recovery, so
    # only baseline/final transient refs become eligible for cleanup.
    assert [item.kind for item in pending_cleanups] == [
        "snapshot_cleanup",
        "snapshot_cleanup",
    ]
    completed_cleanups = await dispatcher.dispatch_pending(run_id="runner-recovery")
    assert [item.kind for item in completed_cleanups] == [
        "snapshot_cleanup",
        "snapshot_cleanup",
    ]
    assert await dispatcher.pending_items(run_id="runner-recovery") == []
    assert staged_ref is not None and _ref_exists(repo, staged_ref)
    assert competing_observations == [
        ("changed by execution\n", True),
        ("changed by execution\n", True),
    ]
    assert (repo / "README.md").read_text() == "baseline\n"
    assert not (repo / "execution-created.txt").exists()

    events = await _events(session_factory, "runner-recovery")
    completion_events = [
        event for event in events if event.event_type == "runner_recovery_completed"
    ]
    assert len(completion_events) == 1
    completion = completion_events[0]
    recovery_id = str(recovery_item.payload["recovery_id"])
    assert completion.payload == {
        "execution_id": execution_id,
        "recovery_id": recovery_id,
        "node_id": node_id,
        "lease_id": lease_id,
        "lease_generation": lease_generation,
        "baseline_snapshot_id": execution_baseline_snapshot_id,
        "baseline_tree_sha": execution_baseline_tree_sha,
        "requested_paths": ["README.md", "execution-created.txt"],
        "restored_paths": ["README.md"],
        "removed_paths": ["execution-created.txt"],
        "recovery_scope": "selective",
        "disposition": "restored_boundary_mismatch",
        "proof_hash": recovery_proof_hash(
            execution_id=execution_id,
            recovery_id=recovery_id,
            node_id=node_id,
            lease_id=lease_id,
            lease_generation=lease_generation,
            baseline_snapshot_id=execution_baseline_snapshot_id,
            baseline_tree_sha=execution_baseline_tree_sha,
            requested_paths=("README.md", "execution-created.txt"),
            restored_paths=("README.md",),
            removed_paths=("execution-created.txt",),
        ),
    }
    attempt = execution_attempts_view(await controller.read_projection("runner-recovery"))[
        execution_id
    ]
    assert attempt.state == "recovered"
    assert attempt.recovery_paths == ("README.md", "execution-created.txt")
    assert attempt.restored_paths == ("README.md",)
    assert attempt.removed_paths == ("execution-created.txt",)
    assert attempt.recovery_proof_hash == completion.payload["proof_hash"]

    lease_revoked = next(
        event
        for event in events
        if event.event_type == "lease_revoked" and event.payload.get("execution_id") == execution_id
    )
    retry_scheduled = next(
        event
        for event in events
        if event.event_type == "runtime_retry_scheduled" and event.payload.get("node_id") == node_id
    )
    ready = next(
        event
        for event in events
        if event.event_type == "node_state_changed"
        and event.payload.get("node_id") == node_id
        and event.payload.get("new_state") == "ready"
        and event.payload.get("trigger") == "runner_recovery_completed_retry_scheduled"
    )
    assert completion.position < lease_revoked.position < retry_scheduled.position < ready.position
    assert (
        node_states_view(await controller.read_projection("runner-recovery")).get(node_id)
        == "ready"
    )

    filesystem_after_completion = (
        (repo / "README.md").read_bytes(),
        (repo / "execution-created.txt").exists(),
    )
    await executor.dispatch(completed_items[0])
    assert await _events(session_factory, "runner-recovery") == events
    assert ((repo / "README.md").read_bytes(), (repo / "execution-created.txt").exists()) == (
        filesystem_after_completion
    )


@pytest.mark.asyncio
async def test_slow_real_recovery_restore_keeps_product_health_responsive(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """A real delayed Git restore must not starve the API's sole asyncio loop."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(session_factory, tmp_path, "recovery-health")
    restorer = DelayedRealRecoveryRestorer()
    executor = _executor(
        session_factory,
        fixture.controller,
        fixture.repo,
        tmp_path,
        runner_recovery_restorer=restorer,
    )
    app = create_app(db_path=":memory:", routine_dirs=[])

    async def health_after_restore_starts() -> tuple[int, float]:
        while not restorer.started.is_set():
            await asyncio.sleep(0.001)
        assert restorer.started_at is not None
        async with AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            response = await client.get("/health")
        return response.status_code, perf_counter() - restorer.started_at

    health_task = asyncio.create_task(health_after_restore_starts())
    release_timer = threading.Timer(0.8, restorer.release.set)
    release_timer.start()
    dispatch_task = asyncio.create_task(executor.dispatch(fixture.item))
    try:
        status_code, elapsed = await asyncio.wait_for(health_task, timeout=2)
        assert status_code == 200
        assert elapsed < 0.3
    finally:
        restorer.release.set()
        release_timer.cancel()
    await asyncio.wait_for(dispatch_task, timeout=3)
    assert restorer.completed.is_set()
    assert (fixture.repo / "README.md").read_text() == "baseline\n"
    assert not (fixture.repo / "execution-created.txt").exists()


@pytest.mark.asyncio
async def test_cancelled_recovery_waits_for_real_restore_before_releasing_worktree_lock(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """Cancellation cannot overlap a later worktree mutation with the restore thread."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(session_factory, tmp_path, "recovery-cancel-lock")
    restorer = DelayedRealRecoveryRestorer()
    shared_lock = asyncio.Lock()
    executor = GraphDispatchExecutor(
        session_factory,
        fixture.controller,
        StaticGraphAgentFactory(AgentRunnerType.CLI_SUBPROCESS),
        worktree_path=fixture.repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "cancel-lock-artifacts"),
        worktree_execution_lock=shared_lock,
        runner_recovery_restorer=restorer,
    )

    dispatch_task = asyncio.create_task(executor.dispatch(fixture.item))
    await asyncio.wait_for(asyncio.to_thread(restorer.started.wait), timeout=2)
    dispatch_task.cancel()
    await asyncio.sleep(0.05)
    assert shared_lock.locked()
    assert not dispatch_task.done()

    competitor_entered = asyncio.Event()
    competitor_observations: list[bool] = []

    async def mutate_after_recovery() -> None:
        async with shared_lock:
            competitor_observations.append(restorer.completed.is_set())
            (fixture.repo / "after-recovery.txt").write_text("serialized mutation\n")
            competitor_entered.set()

    competitor = asyncio.create_task(mutate_after_recovery())
    await asyncio.sleep(0.05)
    assert not competitor_entered.is_set()
    assert competitor_observations == []

    restorer.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(dispatch_task, timeout=3)
    await asyncio.wait_for(competitor, timeout=2)

    assert competitor_observations == [True]
    assert (fixture.repo / "README.md").read_text() == "baseline\n"
    assert not (fixture.repo / "execution-created.txt").exists()
    assert (fixture.repo / "after-recovery.txt").read_text() == "serialized mutation\n"


@pytest.mark.asyncio
async def test_runner_recovery_dispatching_outbox_is_redelivered_after_restart(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(session_factory, tmp_path, "recovery-restart")
    await _set_outbox_status(session_factory, fixture.item.outbox_id, "dispatching")
    executor = _executor(session_factory, fixture.controller, fixture.repo, tmp_path)

    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    report = await recover(session_factory, dispatcher, run_id="recovery-restart")

    assert [item.kind for item in report.redispatched] == ["runner_recovery"]
    pending_cleanups = await dispatcher.pending_items(run_id="recovery-restart")
    assert [item.kind for item in pending_cleanups] == [
        "snapshot_cleanup",
        "snapshot_cleanup",
    ]
    completed_cleanups = await dispatcher.dispatch_pending(run_id="recovery-restart")
    assert [item.kind for item in completed_cleanups] == [
        "snapshot_cleanup",
        "snapshot_cleanup",
    ]
    assert await dispatcher.pending_items(run_id="recovery-restart") == []
    assert report.redispatched[0].outbox_id == fixture.item.outbox_id
    assert await _outbox_status(session_factory, fixture.item.outbox_id) == "completed"
    assert (fixture.repo / "README.md").read_text() == "baseline\n"
    assert not (fixture.repo / "execution-created.txt").exists()
    assert (
        _event_types(await _events(session_factory, "recovery-restart")).count(
            "runner_recovery_completed"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_runner_recovery_retry_after_completion_append_failure_is_idempotent(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-completion-retry",
        controller_type=FailOnceCompletionController,
    )
    clock = FixedClock()
    dispatcher = OutboxDispatcher(
        session_factory,
        _executor(session_factory, fixture.controller, fixture.repo, tmp_path),
        clock,
        retry_jitter_seconds=0,
    )

    assert await dispatcher.dispatch_pending(run_id="recovery-completion-retry") == []
    assert (fixture.repo / "README.md").read_text() == "baseline\n"
    assert not (fixture.repo / "execution-created.txt").exists()
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, "recovery-completion-retry")
    )
    assert await _outbox_status(session_factory, fixture.item.outbox_id) == "pending"

    clock.advance(2)
    await dispatcher.dispatch_pending(run_id="recovery-completion-retry")
    assert await _outbox_status(session_factory, fixture.item.outbox_id) == "completed"
    assert (
        _event_types(await _events(session_factory, "recovery-completion-retry")).count(
            "runner_recovery_completed"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_runner_recovery_wrong_baseline_tree_is_retryable_worktree_error(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-wrong-tree",
        baseline_tree_sha="a" * 40,
    )
    executor = _executor(session_factory, fixture.controller, fixture.repo, tmp_path)

    with pytest.raises(RecoveryRestoreError) as caught:
        await executor.dispatch(fixture.item)
    assert isinstance(caught.value.__cause__, WorktreeError)
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, "recovery-wrong-tree")
    )

    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock(), retry_jitter_seconds=0)
    assert await dispatcher.dispatch_pending(run_id="recovery-wrong-tree") == []
    assert await _outbox_status(session_factory, fixture.item.outbox_id) == "pending"


@pytest.mark.asyncio
async def test_runner_recovery_rejects_malformed_or_missing_canonical_request(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    repo = tmp_path / "malformed-recovery"
    _init_repo(repo)
    controller = GraphController(
        session_factory, FixedClock(), SequentialIds(), auto_dispatch=False
    )
    executor = _executor(session_factory, controller, repo, tmp_path)

    missing = _recovery_item(
        "missing-request", "recovery-missing", execution_id="execution-missing"
    )
    with pytest.raises(RecoveryEventError, match="unknown runner_recovery_requested"):
        await executor.dispatch(missing)

    fixture = await _recovery_fixture(session_factory, tmp_path, "malformed-request")
    malformed_payload = dict(fixture.item.payload)
    malformed_payload.pop("node_id")
    malformed = replace(fixture.item, payload=malformed_payload)
    with pytest.raises(RecoveryEventError, match="malformed requested event"):
        await _executor(session_factory, fixture.controller, fixture.repo, tmp_path).dispatch(
            malformed
        )


@pytest.mark.asyncio
async def test_runner_recovery_wraps_real_controller_completion_rejection(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-completion-rejected",
        controller_type=RejectingCompletionController,
    )

    with pytest.raises(RecoveryCompletionRejectedError, match="recovery proof conflicts"):
        await _executor(session_factory, fixture.controller, fixture.repo, tmp_path).dispatch(
            fixture.item
        )
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, "recovery-completion-rejected")
    )
    assert any(
        event.event_type == "command_rejected"
        and event.payload.get("command_type") == "complete_runner_recovery"
        for event in await _events(session_factory, "recovery-completion-rejected")
    )


@pytest.mark.asyncio
async def test_runner_recovery_wraps_concrete_restore_failures(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    restorer = FailingGitRecoveryRestorer()
    cause_type = GitError
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(session_factory, tmp_path, f"recovery-{cause_type.__name__}")

    with pytest.raises(RecoveryRestoreError) as caught:
        await _executor(
            session_factory,
            fixture.controller,
            fixture.repo,
            tmp_path,
            runner_recovery_restorer=restorer,
        ).dispatch(fixture.item)
    assert isinstance(caught.value.__cause__, cause_type)
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, f"recovery-{cause_type.__name__}")
    )


@pytest.mark.asyncio
async def test_runner_recovery_wraps_concrete_worktree_restore_failures(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """A worktree restore failure keeps recovery retryable and preserves its cause."""
    _, session_factory = recovery_db
    run_id = "recovery-WorktreeError"
    fixture = await _recovery_fixture(session_factory, tmp_path, run_id)

    with pytest.raises(RecoveryRestoreError) as caught:
        await _executor(
            session_factory,
            fixture.controller,
            fixture.repo,
            tmp_path,
            runner_recovery_restorer=FailingWorktreeRecoveryRestorer(),
        ).dispatch(fixture.item)
    assert isinstance(caught.value.__cause__, WorktreeError)
    assert not any(
        event.event_type == "runner_recovery_completed"
        for event in await _events(session_factory, run_id)
    )


@pytest.mark.asyncio
async def test_runner_recovery_restores_rename_copy_and_file_directory_transition_selectively(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    _, session_factory = recovery_db
    fixture = await _topology_recovery_fixture(session_factory, tmp_path)

    await OutboxDispatcher(
        session_factory,
        _executor(session_factory, fixture.controller, fixture.repo, tmp_path),
        FixedClock(),
    ).dispatch_pending(run_id="recovery-topology")

    assert (fixture.repo / "renamed-from.txt").read_text() == "rename source\n"
    assert not (fixture.repo / "renamed-to.txt").exists()
    assert (fixture.repo / "copied-source.txt").read_text() == "copy source\n"
    assert not (fixture.repo / "copied-target.txt").exists()
    assert (fixture.repo / "shape").is_file()
    assert (fixture.repo / "shape").read_text() == "a baseline file\n"
    assert (fixture.repo / "unrelated.txt").read_text() == "preserve this external change\n"


@pytest.mark.asyncio
async def test_concurrent_witnessed_finalize_and_recovery_has_one_durable_winner(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """Production finalization and restart recovery race through one SQLite log."""
    _, session_factory = recovery_db
    fixture = await _witnessed_fixture(session_factory, tmp_path)

    results = await asyncio.gather(
        fixture.executor._completion.finalize_runner_execution(fixture.context),
        fixture.executor._completion.request_runner_recovery(
            fixture.context,
            "runner_died",
            error_detail="concurrent restart observed no process owner",
        ),
        return_exceptions=True,
    )

    events = await _events(session_factory, "recovery-finalize-race")
    finalized = [
        item
        for item in events
        if item.event_type == "runner_execution_finalized"
        and item.payload.get("execution_id") == fixture.execution_id
    ]
    requested = [
        item
        for item in events
        if item.event_type == "runner_recovery_requested"
        and item.payload.get("execution_id") == fixture.execution_id
    ]
    assert (len(finalized), len(requested)) in {(1, 0), (0, 1)}

    if requested:
        await fixture.dispatcher.dispatch_pending(
            run_id="recovery-finalize-race",
            allowed_kinds=frozenset({"runner_recovery"}),
        )
    final_events = await _events(session_factory, "recovery-finalize-race")
    accepted = [
        item
        for item in final_events
        if item.event_type == "callback_accepted"
        and item.payload.get("execution_id") == fixture.execution_id
    ]
    recovered = [
        item
        for item in final_events
        if item.event_type == "runner_recovery_completed"
        and item.payload.get("execution_id") == fixture.execution_id
    ]
    assert (len(finalized), len(accepted), len(recovered)) in {(1, 1, 0), (0, 0, 1)}
    attempt = execution_attempts_view(
        await fixture.controller.read_projection("recovery-finalize-race")
    )[fixture.execution_id]
    assert attempt.state in {"finalized", "recovered"}
    assert attempt.completion_disposition in {
        "finalized_accepted",
        "restored_boundary_mismatch",
    }
    assert sum(not isinstance(item, Exception) for item in results) >= 1
    assert _ref_exists(fixture.repo, fixture.staged_ref)


@pytest.mark.asyncio
async def test_restart_after_finalization_before_outbox_ack_does_not_refinalize(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """A crash after the atomic append may redeliver effects, never acceptance."""
    _, session_factory = recovery_db
    fixture = await _witnessed_fixture(session_factory, tmp_path)
    await fixture.executor._completion.finalize_runner_execution(fixture.context)
    before = await _events(session_factory, "recovery-finalize-race")
    assert _event_types(before).count("runner_execution_finalized") == 1
    assert _event_types(before).count("callback_accepted") == 1

    pending = await fixture.dispatcher.pending_items(run_id="recovery-finalize-race")
    assert pending
    await _set_outbox_status(session_factory, pending[0].outbox_id, "dispatching")
    restarted_executor = GraphDispatchExecutor(
        session_factory,
        fixture.controller,
        StaticGraphAgentFactory(AgentRunnerType.CLI_SUBPROCESS),
        worktree_path=fixture.repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "race-artifacts"),
    )
    restarted_dispatcher = OutboxDispatcher(session_factory, restarted_executor, FixedClock())
    report = await recover(
        session_factory,
        restarted_dispatcher,
        run_id="recovery-finalize-race",
    )
    await restarted_executor.reconcile_execution_attempts("recovery-finalize-race")

    after = await _events(session_factory, "recovery-finalize-race")
    assert _event_types(after).count("runner_execution_finalized") == 1
    assert _event_types(after).count("callback_accepted") == 1
    assert not any(
        item.event_type in {"runner_recovery_requested", "runner_recovery_completed"}
        and item.payload.get("execution_id") == fixture.execution_id
        for item in after
    )
    assert any(item.outbox_id == pending[0].outbox_id for item in report.redispatched)


@pytest.mark.asyncio
async def test_restart_with_staged_close_intent_and_no_live_runner_recovers_without_witness(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """A staged answer whose runner died with the previous server goes to recovery."""
    _, session_factory = recovery_db
    fixture = await _witnessed_fixture(session_factory, tmp_path, witness=False)
    before = execution_attempts_view(
        await fixture.controller.read_projection("recovery-finalize-race")
    )[fixture.execution_id]
    assert before.state == "submission_staged"
    assert before.close_request_id is not None

    restarted_executor = GraphDispatchExecutor(
        session_factory,
        fixture.controller,
        StaticGraphAgentFactory(AgentRunnerType.CLI_SUBPROCESS),
        worktree_path=fixture.repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "restart-artifacts"),
    )
    # The runner died with the previous server, so the staged execution goes to
    # recovery instead of waiting for a witness that can never arrive.
    await restarted_executor.reconcile_execution_attempts("recovery-finalize-race")

    events = await _events(session_factory, "recovery-finalize-race")
    assert not any(
        event.event_type in {"runner_completion_witnessed", "runner_execution_finalized"}
        and event.payload.get("execution_id") == fixture.execution_id
        for event in events
    )
    assert any(
        event.event_type == "runner_recovery_requested"
        and event.payload.get("execution_id") == fixture.execution_id
        for event in events
    )


@pytest.mark.asyncio
async def test_semantic_recovery_without_diagnostic_evidence_cannot_retry(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """Controller policy rejects retry without evidence; restore plumbing is joined elsewhere."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-semantic-no-evidence",
        recovery_reason="candidate_check_failed",
        error_detail=None,
        retry_after_recovery=True,
    )
    await _complete_semantic_recovery_command(fixture)

    projection = await fixture.controller.read_projection("recovery-semantic-no-evidence")
    attempt = execution_attempts_view(projection)[fixture.execution_id]
    assert attempt.state == "recovered"
    assert node_states_view(projection)[attempt.node_id] == "failed"
    assert not any(
        event.event_type == "runtime_retry_scheduled"
        for event in await _events(session_factory, "recovery-semantic-no-evidence")
    )


@pytest.mark.asyncio
async def test_invalid_planner_recovery_without_diagnostic_evidence_cannot_retry(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """Controller policy rejects a planner retry flag without proposal evidence."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-planner-no-evidence",
        recovery_reason="invalid_planner_proposal",
        error_detail=None,
        retry_after_recovery=True,
    )
    await _complete_semantic_recovery_command(fixture)

    projection = await fixture.controller.read_projection("recovery-planner-no-evidence")
    attempt = execution_attempts_view(projection)[fixture.execution_id]
    assert attempt.state == "recovered"
    assert node_states_view(projection)[attempt.node_id] == "failed"
    assert not any(
        event.event_type == "runtime_retry_scheduled"
        for event in await _events(session_factory, "recovery-planner-no-evidence")
    )


@pytest.mark.asyncio
async def test_semantic_recovery_with_bound_candidate_and_allowance_retries(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """Controller policy retries a bounded semantic correction with retained evidence."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-semantic-valid",
        recovery_reason="candidate_check_failed",
        error_detail="the exact candidate failed the bound acceptance check",
        retry_after_recovery=True,
    )
    await _complete_semantic_recovery_command(fixture)

    projection = await fixture.controller.read_projection("recovery-semantic-valid")
    attempt = execution_attempts_view(projection)[fixture.execution_id]
    assert attempt.state == "recovered"
    assert node_states_view(projection)[attempt.node_id] == "ready"
    assert any(
        event.event_type == "runtime_retry_scheduled"
        for event in await _events(session_factory, "recovery-semantic-valid")
    )
    assert attempt.recovery_snapshot_ref is not None
    assert _ref_exists(fixture.repo, attempt.recovery_snapshot_ref)


@pytest.mark.asyncio
async def test_semantic_recovery_at_attempt_limit_stops_dispatch(
    recovery_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], tmp_path: Path
) -> None:
    """A valid correction cannot spend an exhausted execution allowance."""
    _, session_factory = recovery_db
    fixture = await _recovery_fixture(
        session_factory,
        tmp_path,
        "recovery-semantic-exhausted",
        recovery_reason="candidate_check_failed",
        error_detail="the exact candidate failed the bound acceptance check",
        retry_after_recovery=True,
        max_attempts=1,
    )
    await _complete_semantic_recovery_command(fixture)

    projection = await fixture.controller.read_projection("recovery-semantic-exhausted")
    attempt = execution_attempts_view(projection)[fixture.execution_id]
    assert node_states_view(projection)[attempt.node_id] == "failed"
    assert not any(
        event.event_type == "runtime_retry_scheduled"
        for event in await _events(session_factory, "recovery-semantic-exhausted")
    )


def _executor(
    session_factory: async_sessionmaker[AsyncSession],
    controller: GraphController,
    repo: Path,
    tmp_path: Path,
    *,
    runner_recovery_restorer: object | None = None,
) -> GraphDispatchExecutor:
    kwargs = (
        {}
        if runner_recovery_restorer is None
        else {"runner_recovery_restorer": runner_recovery_restorer}
    )
    return GraphDispatchExecutor(
        session_factory,
        controller,
        StaticGraphAgentFactory(AgentRunnerType.CLI_SUBPROCESS),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        **kwargs,
    )


async def _recovery_fixture(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    run_id: str,
    *,
    baseline_tree_sha: str | None = None,
    controller_type: type[GraphController] = GraphController,
    recovery_reason: str | None = None,
    error_detail: str | None = "the candidate failed its bound check",
    retry_after_recovery: bool = True,
    max_attempts: int = 3,
) -> RecoveryFixture:
    if recovery_reason is None:
        selected_controller_type = (
            WrongBaselineTreeController if baseline_tree_sha is not None else controller_type
        )
        return await _joined_boundary_mismatch_fixture(
            session_factory,
            tmp_path,
            run_id,
            controller_type=selected_controller_type,
        )
    repo = tmp_path / run_id
    _init_repo(repo)
    baseline = snapshot(repo, f"{run_id} baseline")
    recorded_tree_sha = baseline_tree_sha or baseline.tree_sha
    controller, lease = await _active_worker_lease(
        session_factory, baseline.id, run_id=run_id, controller_type=controller_type
    )
    node_id = str(lease["node_id"])
    lease_id = str(lease["lease_id"])
    execution_id = str(lease["execution_id"])
    lease_generation = int(lease["generation"])
    baseline_entries = [_entry("README.md", "clean", _fingerprint("baseline\n"))]
    staged = snapshot(repo, f"{run_id} staged", snapshot_id="b" * 31 + "c")
    await _command(
        controller,
        run_id,
        "record_runner_baseline",
        {
            "execution_id": execution_id,
            "node_id": node_id,
            "lease_id": lease_id,
            "lease_generation": lease_generation,
            "baseline_snapshot_id": baseline.id,
            "baseline_snapshot_ref": baseline.ref,
            "baseline_commit_sha": baseline.commit_sha,
            "baseline_tree_sha": recorded_tree_sha,
            "entries": baseline_entries,
            "boundary_hash": boundary_manifest_hash(recorded_tree_sha, baseline_entries),
            "cache_roots": [],
        },
    )
    await _command(
        controller,
        run_id,
        "stage_runner_submission",
        {
            "execution_id": execution_id,
            "node_id": node_id,
            "lease_id": lease_id,
            "lease_generation": lease_generation,
            "base_snapshot_id": baseline.id,
            "observed_graph_position": await controller.current_position(run_id),
            "idempotency_key": f"{run_id}-submit",
            "payload": {},
            "is_mutating": False,
            "complete_node": False,
            "new_state": "completed",
            "staged_snapshot_id": staged.id,
            "staged_snapshot_ref": staged.ref,
            "staged_commit_sha": staged.commit_sha,
            "staged_tree_sha": staged.tree_sha,
            "boundary_hash": boundary_manifest_hash(baseline.tree_sha, baseline_entries),
            "boundary_entries": baseline_entries,
        },
    )
    (repo / "README.md").write_text("changed by execution\n")
    (repo / "execution-created.txt").write_text("must be removed\n")
    final = snapshot(repo, f"{run_id} final")
    final_entries = [
        _entry("README.md", "modified", _fingerprint("changed by execution\n")),
        _entry("execution-created.txt", "untracked", _fingerprint("must be removed\n")),
    ]
    result = await _command(
        controller,
        run_id,
        "request_runner_recovery",
        {
            "execution_id": execution_id,
            "node_id": node_id,
            "lease_id": lease_id,
            "lease_generation": lease_generation,
            "reason": recovery_reason,
            "error_detail": error_detail,
            "max_attempts": max_attempts,
            "retry_after_recovery": retry_after_recovery,
            "recovery_snapshot_id": final.id,
            "recovery_snapshot_ref": final.ref,
            "recovery_commit_sha": final.commit_sha,
            "final_tree_sha": final.tree_sha,
            "boundary_hash": boundary_manifest_hash(final.tree_sha, final_entries),
            "boundary_entries": final_entries,
        },
    )
    item = next(item for item in result.outbox_items if item.kind == "runner_recovery")
    await _complete_prior_agent_dispatches(session_factory, run_id)
    await OutboxDispatcher(
        session_factory,
        _executor(session_factory, controller, repo, tmp_path),
        FixedClock(),
    ).dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"snapshot_publish"}))
    return RecoveryFixture(
        controller=controller,
        repo=repo,
        item=item,
        baseline_snapshot_id=baseline.id,
        baseline_tree_sha=recorded_tree_sha,
        execution_id=execution_id,
    )


async def _complete_semantic_recovery_command(fixture: RecoveryFixture) -> None:
    """Exercise retry policy at the controller command boundary with real Git restore."""
    attempt = execution_attempts_view(
        await fixture.controller.read_projection(fixture.item.run_id)
    )[fixture.execution_id]
    assert attempt.state == "recovery_requested"
    restored = restore_paths(
        fixture.repo,
        attempt.baseline_snapshot_id,
        attempt.recovery_paths,
        expected_tree_sha=attempt.baseline_tree_sha,
    )
    proof = recovery_proof_hash(
        execution_id=fixture.execution_id,
        recovery_id=attempt.recovery_id,
        node_id=attempt.node_id,
        lease_id=attempt.lease_id,
        lease_generation=attempt.lease_generation,
        baseline_snapshot_id=attempt.baseline_snapshot_id,
        baseline_tree_sha=attempt.baseline_tree_sha,
        requested_paths=restored.requested_paths,
        restored_paths=restored.restored_paths,
        removed_paths=restored.removed_paths,
    )
    completion = await _command(
        fixture.controller,
        fixture.item.run_id,
        "complete_runner_recovery",
        {
            "execution_id": fixture.execution_id,
            "recovery_id": attempt.recovery_id,
            "node_id": attempt.node_id,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "baseline_snapshot_id": attempt.baseline_snapshot_id,
            "baseline_tree_sha": attempt.baseline_tree_sha,
            "requested_paths": list(restored.requested_paths),
            "restored_paths": list(restored.restored_paths),
            "removed_paths": list(restored.removed_paths),
            "recovery_scope": "selective",
            "proof_hash": proof,
        },
    )
    assert any(event.event_type == "runner_recovery_completed" for event in completion.events)


async def _joined_boundary_mismatch_fixture(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    run_id: str,
    *,
    controller_type: type[GraphController] = GraphController,
    prepare_repo: Callable[[Path], object] | None = None,
    runner_factory: Callable[[Path], PostSubmissionWriterRunner] | None = None,
    external_after_capture: Callable[[Path], object] | None = None,
) -> RecoveryFixture:
    """Create a recoverable mismatch through a real joined runner execution."""
    repo = tmp_path / run_id
    _init_repo(repo)
    if prepare_repo is not None:
        prepare_repo(repo)
    lease_snapshot = snapshot(repo, f"{run_id} lease base")
    controller, lease = await _active_worker_lease(
        session_factory,
        lease_snapshot.id,
        run_id=run_id,
        controller_type=controller_type,
    )
    execution_id = str(lease["execution_id"])
    runner = PostSubmissionWriterRunner(repo) if runner_factory is None else runner_factory(repo)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        PostSubmissionWriterFactory(runner),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / f"{run_id}-artifacts"),
        runner_recovery_restorer=_CrashBeforeRecoveryRestore(),
    )
    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    dispatched = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"agent_dispatch"})
    )
    assert [item.kind for item in dispatched] == ["agent_dispatch"]
    await asyncio.wait_for(runner.submission_staged.wait(), timeout=5)
    with pytest.raises((_RecoveryBoundaryCrash, WorktreeSettlementError)):
        await executor.wait_for_all(timeout_seconds=10)
    assert runner.submitted and runner.returned
    attempt = execution_attempts_view(await controller.read_projection(run_id))[execution_id]
    assert attempt.state == "recovery_requested"
    assert attempt.runner_return_kind == "terminal_answer_completed"
    assert attempt.recovery_reason == "boundary_mismatch"

    # A replacement executor owns a fresh lock after the simulated crash and
    # redelivers the still-pending durable recovery through the real effect.
    executor = _executor(session_factory, controller, repo, tmp_path)
    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    close_items = await dispatcher.dispatch_pending(
        run_id=run_id, allowed_kinds=frozenset({"runner_close"})
    )
    assert [item.kind for item in close_items] == ["runner_close"]
    async with session_factory() as session:
        runtime_rows = (
            await session.scalars(
                select(EventV2Model).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                )
            )
        ).all()
    assert any(
        (payload := json.loads(row.payload)).get("state") == "non_process_exited"
        and payload.get("execution_id") == execution_id
        for row in runtime_rows
    )
    recovery_item = next(
        item
        for item in await dispatcher.pending_items(run_id=run_id)
        if item.kind == "runner_recovery"
    )
    await dispatcher.dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"snapshot_publish"}))
    if external_after_capture is not None:
        external_after_capture(repo)
    return RecoveryFixture(
        controller=controller,
        repo=repo,
        item=recovery_item,
        baseline_snapshot_id=attempt.baseline_snapshot_id,
        baseline_tree_sha=attempt.baseline_tree_sha,
        execution_id=execution_id,
    )


async def _witnessed_fixture(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path, *, witness: bool = True
) -> WitnessedFixture:
    run_id = "recovery-finalize-race"
    repo = tmp_path / run_id
    _init_repo(repo)
    baseline = snapshot(repo, "race baseline")
    controller, lease = await _active_worker_lease(session_factory, baseline.id, run_id=run_id)
    node_id = str(lease["node_id"])
    lease_id = str(lease["lease_id"])
    execution_id = str(lease["execution_id"])
    generation = int(lease["generation"])
    entries = [_entry("README.md", "clean", _fingerprint("baseline\n"))]
    await _command(
        controller,
        run_id,
        "record_runner_baseline",
        {
            "execution_id": execution_id,
            "node_id": node_id,
            "lease_id": lease_id,
            "lease_generation": generation,
            "baseline_snapshot_id": baseline.id,
            "baseline_snapshot_ref": baseline.ref,
            "baseline_commit_sha": baseline.commit_sha,
            "baseline_tree_sha": baseline.tree_sha,
            "entries": entries,
            "boundary_hash": boundary_manifest_hash(baseline.tree_sha, entries),
            "cache_roots": [],
        },
    )
    await _record_non_process_runner(session_factory, run_id, lease)
    staged = snapshot(repo, "race staged", snapshot_id="e" * 32)
    callback_payload: dict[str, object] = {"output_records": []}
    artifact_store = FilesystemArtifactStore(tmp_path / "race-artifacts")
    payload_ref = await artifact_store.put(
        canonical_callback_payload_bytes(callback_payload),
        media_type="application/json",
        encoding="utf-8",
    )
    payload_hash, _ = callback_payload_identity(callback_payload)
    await _command(
        controller,
        run_id,
        "stage_runner_submission",
        {
            "execution_id": execution_id,
            "node_id": node_id,
            "lease_id": lease_id,
            "lease_generation": generation,
            "base_snapshot_id": baseline.id,
            "observed_graph_position": await controller.current_position(run_id),
            "idempotency_key": "race-submit",
            "payload": callback_payload,
            "payload_ref": payload_ref.model_dump(mode="json"),
            "payload_hash": payload_hash,
            "is_mutating": False,
            "complete_node": False,
            "new_state": "completed",
            "staged_snapshot_id": staged.id,
            "staged_snapshot_ref": staged.ref,
            "staged_commit_sha": staged.commit_sha,
            "staged_tree_sha": staged.tree_sha,
            "boundary_hash": boundary_manifest_hash(staged.tree_sha, entries),
            "boundary_entries": entries,
        },
    )
    attempt = execution_attempts_view(await controller.read_projection(run_id))[execution_id]
    if witness:
        final = snapshot(repo, "race final", snapshot_id="f" * 32)
        await _command(
            controller,
            run_id,
            "witness_runner_completion",
            {
                "execution_id": execution_id,
                "node_id": node_id,
                "lease_id": lease_id,
                "lease_generation": generation,
                "staged_payload_hash": attempt.payload_hash,
                "staged_payload_size_bytes": attempt.payload_size_bytes,
                "staged_snapshot_id": staged.id,
                "staged_snapshot_ref": staged.ref,
                "staged_commit_sha": staged.commit_sha,
                "staged_tree_sha": staged.tree_sha,
                "staged_boundary_hash": attempt.staged_boundary_hash,
                "runner_return_kind": "successful_return",
                "close_request_id": attempt.close_request_id,
                "final_snapshot_id": final.id,
                "final_snapshot_ref": final.ref,
                "final_commit_sha": final.commit_sha,
                "final_tree_sha": final.tree_sha,
                "boundary_hash": boundary_manifest_hash(final.tree_sha, entries),
                "boundary_entries": entries,
            },
        )
    await _complete_prior_agent_dispatches(session_factory, run_id)
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        StaticGraphAgentFactory(AgentRunnerType.CLI_SUBPROCESS),
        worktree_path=repo,
        artifact_store=artifact_store,
    )
    dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
    await dispatcher.dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"snapshot_publish"}))
    context = await executor._reattached_execution_context(run_id, attempt)
    return WitnessedFixture(
        controller=controller,
        executor=executor,
        dispatcher=dispatcher,
        context=context,
        repo=repo,
        execution_id=execution_id,
        staged_ref=staged.ref,
    )


async def _topology_recovery_fixture(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> RecoveryFixture:
    run_id = "recovery-topology"

    def prepare_repo(path: Path) -> None:
        for name, contents in {
            "renamed-from.txt": "rename source\n",
            "copied-source.txt": "copy source\n",
            "shape": "a baseline file\n",
            "unrelated.txt": "baseline unrelated\n",
        }.items():
            (path / name).write_text(contents)
        _commit_all(path, "topology baseline")

    def mutate_topology(path: Path) -> None:
        (path / "renamed-from.txt").rename(path / "renamed-to.txt")
        (path / "copied-target.txt").write_text("copy source\n")
        (path / "shape").unlink()
        (path / "shape").mkdir()
        (path / "shape" / "child.txt").write_text("directory replacement\n")

    fixture = await _joined_boundary_mismatch_fixture(
        session_factory,
        tmp_path,
        run_id,
        prepare_repo=prepare_repo,
        runner_factory=lambda repo: PostSubmissionWriterRunner(
            repo,
            before_submit=lambda path: None,
            after_submit=mutate_topology,
        ),
        external_after_capture=lambda repo: (repo / "unrelated.txt").write_text(
            "preserve this external change\n"
        ),
    )
    return fixture


async def _active_worker_lease(
    session_factory: async_sessionmaker[AsyncSession],
    baseline_snapshot_id: str,
    *,
    run_id: str = "runner-recovery",
    controller_type: type[GraphController] = GraphController,
) -> tuple[GraphController, dict[str, object]]:
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(session_factory, _routine(), run_id=run_id, clock=clock, id_gen=ids)
    controller = controller_type(session_factory, clock, ids, auto_dispatch=False)
    accepted = await _command(controller, run_id, "accept_run")
    await _command(controller, run_id, "start", expected_position=accepted.projection_position)
    scheduled = await _command(
        controller,
        run_id,
        "schedule_tick",
        {"base_snapshot_id": baseline_snapshot_id, "max_grants": 1, "lease_seconds": 60},
    )
    lease = next(event.payload for event in scheduled.events if event.event_type == "lease_granted")
    return controller, lease


async def _record_non_process_runner(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    lease: dict[str, object],
) -> None:
    """Give a synthetic controller-only execution its durable writer identity."""
    async with session_factory() as session:
        await create_wired_event_store_v2(session).append(
            GraphRunnerRuntimeObserved(
                timestamp=datetime.now(UTC),
                run_id=run_id,
                node_id=str(lease["node_id"]),
                execution_id=str(lease["execution_id"]),
                lease_id=str(lease["lease_id"]),
                lease_generation=int(lease["generation"]),
                runner_type="scripted_in_process",
                capability_mode="non_process_owning",
                state="non_process_owning",
                reason="controller-only fixture has no active external writer",
            )
        )
        await commit_with_event_outbox(session)


async def _settle_synthetic_close(
    session_factory: async_sessionmaker[AsyncSession],
    controller: GraphController,
    repo: Path,
    tmp_path: Path,
    run_id: str,
    execution_id: str,
) -> None:
    """A controller-only fixture records and drains its already completed close."""
    attempt = execution_attempts_view(await controller.read_projection(run_id))[execution_id]
    assert attempt.close_request_id is not None
    async with session_factory() as session:
        await create_wired_event_store_v2(session).append(
            GraphRunnerCloseDeliveryObserved(
                timestamp=datetime.now(UTC),
                run_id=run_id,
                execution_id=execution_id,
                close_request_id=attempt.close_request_id,
                state="already_completed",
                reason="controller-only fixture has no active transport",
            )
        )
        await commit_with_event_outbox(session)
    await OutboxDispatcher(
        session_factory,
        _executor(session_factory, controller, repo, tmp_path),
        FixedClock(),
    ).dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"runner_close"}))


async def _command(
    controller: GraphController,
    run_id: str,
    command_type: str,
    payload: dict[str, object] | None = None,
    *,
    expected_position: int | None = None,
):
    if command_type in {
        "record_runner_baseline",
        "stage_runner_submission",
        "witness_runner_completion",
        "finalize_runner_execution",
        "request_runner_recovery",
    }:
        payload = dict(payload or {})
        authority_hash = cache_authority_binding(await controller.read_projection(run_id)).hash
        payload.setdefault("cache_authority_hash", authority_hash)
        if command_type == "record_runner_baseline":
            entries_key = "entries"
            tree_key = "baseline_tree_sha"
        elif command_type == "stage_runner_submission":
            entries_key = "boundary_entries"
            tree_key = "staged_tree_sha"
        elif command_type in {"witness_runner_completion", "finalize_runner_execution"}:
            entries_key = "boundary_entries"
            tree_key = "final_tree_sha"
        else:
            entries_key = "boundary_entries"
            tree_key = "final_tree_sha"
        if entries_key in payload and tree_key in payload:
            payload["boundary_hash"] = boundary_manifest_hash(
                str(payload[tree_key]),
                payload[entries_key],
                payload.get("cache_status_evidence", []),
                authority_hash,
            )
        if command_type == "finalize_runner_execution":
            attempt = execution_attempts_view(await controller.read_projection(run_id))[
                str(payload["execution_id"])
            ]
            witnessed = await _command(
                controller,
                run_id,
                "witness_runner_completion",
                {
                    **payload,
                    "staged_payload_hash": attempt.payload_hash,
                    "staged_payload_size_bytes": attempt.payload_size_bytes,
                    "staged_snapshot_id": attempt.staged_snapshot_id,
                    "staged_snapshot_ref": attempt.staged_snapshot_ref,
                    "staged_commit_sha": attempt.staged_commit_sha,
                    "staged_tree_sha": attempt.staged_tree_sha,
                    "staged_boundary_hash": attempt.staged_boundary_hash,
                    "runner_return_kind": "successful_return",
                },
                expected_position=expected_position,
            )
            if any(
                event.event_type in {"runner_boundary_mismatch", "command_rejected"}
                for event in witnessed.events
            ):
                return witnessed
            expected_position = witnessed.projection_position
        return await controller.handle_runtime_boundary_command(
            run_id,
            await controller.current_position(run_id)
            if expected_position is None
            else expected_position,
            command_type,
            payload,
            getattr(controller, "_runtime_boundary_capability"),
        )
    return await controller.handle_command(
        run_id,
        await controller.current_position(run_id)
        if expected_position is None
        else expected_position,
        command_type,
        payload,
    )


async def _events(session_factory: async_sessionmaker[AsyncSession], run_id: str):
    async with session_factory() as session:
        return await GraphEventStore(session).read_run(run_id)


async def _complete_prior_agent_dispatches(
    session_factory: async_sessionmaker[AsyncSession], run_id: str
) -> None:
    """Remove the lease setup's unrelated dispatch intent from this focused drive."""
    async with session_factory() as session:
        async with session.begin():
            rows = (
                await session.execute(
                    select(GraphOutboxModel).where(
                        GraphOutboxModel.run_id == run_id,
                        GraphOutboxModel.kind == "agent_dispatch",
                    )
                )
            ).scalars()
            for row in rows:
                row.status = "completed"


async def _wait_for_outbox_dispatching(
    session_factory: async_sessionmaker[AsyncSession], outbox_id: int
) -> None:
    """Synchronize against the real dispatcher claim before releasing the lock."""
    for _ in range(20):
        async with session_factory() as session:
            row = await session.get(GraphOutboxModel, outbox_id)
            if row is not None and row.status == "dispatching":
                return
        await asyncio.sleep(0)
    raise AssertionError("runner recovery outbox item was not claimed for dispatch")


async def _set_outbox_status(
    session_factory: async_sessionmaker[AsyncSession], outbox_id: int, status: str
) -> None:
    async with session_factory() as session:
        async with session.begin():
            row = await session.get(GraphOutboxModel, outbox_id)
            assert row is not None
            row.status = status


async def _outbox_status(session_factory: async_sessionmaker[AsyncSession], outbox_id: int) -> str:
    async with session_factory() as session:
        row = await session.get(GraphOutboxModel, outbox_id)
        assert row is not None
        return str(row.status)


def _recovery_item(run_id: str, recovery_id: str, *, execution_id: str) -> OutboxItem:
    now = FixedClock().now()
    return OutboxItem(
        outbox_id=1,
        event_id=f"outbox-{recovery_id}",
        run_id=run_id,
        kind="runner_recovery",
        payload={"recovery_id": recovery_id, "execution_id": execution_id},
        status="pending",
        attempts=0,
        created_at=now,
        updated_at=now,
        next_attempt_at=None,
        last_error=None,
    )


def _event_types(events: list[EventEnvelope]) -> list[str]:
    return [event.event_type for event in events]


def _entry(
    path: str,
    status: str,
    fingerprint: str,
    *,
    file_type: str = "file",
) -> dict[str, str]:
    return {
        "path": path,
        "kind": "tracked" if path == "README.md" else "untracked",
        "status": status,
        "fingerprint": fingerprint,
        "file_type": file_type,
    }


def _fingerprint(contents: str) -> str:
    return f"sha256:{hashlib.sha256(contents.encode()).hexdigest()}"


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "runner-recovery",
            "name": "Runner Recovery",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Recover a runner boundary",
                            "task_context": "Exercise the durable recovery path.",
                            "requirements": [{"id": "req-1", "desc": "Recovery is proven."}],
                        }
                    ],
                }
            ],
        }
    )


def _init_repo(path: Path) -> None:
    path.mkdir()
    (path / "README.md").write_text("baseline\n")
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "add", "README.md"], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def _ref_exists(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", ref],
            cwd=repo,
            check=False,
            timeout=30,
        ).returncode
        == 0
    )


def _commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            message,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
