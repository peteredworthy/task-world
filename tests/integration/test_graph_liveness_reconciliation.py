"""Runtime graph-driver liveness reconciliation through the signal queue."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig, RunStatus
from orchestrator.db import (
    EventV2Model,
    GraphProjectionCheckpointModel,
    GraphRuntimeSupervisionRepository,
    commit_with_event_outbox,
    create_wired_event_store_v2,
    create_engine,
    create_session_factory,
    init_db,
)
from tests.run_metadata_fixtures import persist_run_fixture
from orchestrator.state.factory import create_run_from_routine
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    OutboxDispatcher,
    RunnerOwnedProcessRegistry,
    read_graph_lifecycle_view,
)
from orchestrator.graph_runtime.process_ownership import (
    read_runner_process_identity,
    signal_exact_runner_process,
)
from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.graph import (
    FailureRecord,
    execution_attempts_view,
    leases_view,
    node_states_view,
    run_state,
)
from orchestrator.runners import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerRuntimeObservationCapability,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    SubmitCallback,
)
from orchestrator.workflow import (
    GraphRunnerRuntimeObserved,
    GraphRunDriver,
    SignalConsumer,
    WorkflowService,
    latest_runtime_observations,
)
from tests.integration.test_graph_run_driver import (
    GradingAgent,
    SubmitAgent,
    _create_graph_run,
    _events,
    _init_repo,
    _routine as _graph_routine,
)
from tests.integration.test_graph_startup_recovery import (
    _build_driver,
    _seed_active_worker_lease,
)
from tests.integration.test_graph_runner_e2e import (
    AgentFactory as GraphAgentFactory,
    FixedClock,
    SequentialIds,
    StagedThenSuccessfulAgent,
    _seed_active_run,
)


class LostSubprocessAgent:
    """Real child disappears while its runner coroutine remains wedged."""

    def __init__(self) -> None:
        self.child_exited = asyncio.Event()
        self.close_requested = asyncio.Event()
        self.process: asyncio.subprocess.Process | None = None
        self.execute_started = False

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="lost-subprocess",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process",
                reason="test runner reports its real host subprocess identity",
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=1,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_requested.set()
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="lost-subprocess-test-turn",
            disposition="stop_sent",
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
        del context, on_checklist_update, on_submit, on_output, on_grade, on_escalation
        self.execute_started = True
        process = await asyncio.create_subprocess_exec("/bin/sh", "-c", "sleep 0.05")
        self.process = process
        assert on_agent_metadata is not None
        await on_agent_metadata({"pid": process.pid})
        try:
            await process.wait()
            self.child_exited.set()
            await self.close_requested.wait()
            return ExecutionResult(success=False)
        finally:
            await process.wait()
            self.child_exited.set()

    async def cancel(self) -> None:
        self.close_requested.set()


class BlockingObservedAgent:
    """Hold an in-process runner task until its owner cancels it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.cancel_count = 0
        self.process: asyncio.subprocess.Process | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="blocking-observed",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="work is contained in the awaited execute task",
            ),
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
        del (
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )
        self.started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")
        finally:
            self.cancelled.set()

    async def cancel(self) -> None:
        self.cancel_count += 1
        self.cancelled.set()


class PausableObservedAgent(BlockingObservedAgent):
    """Awaited in-process owner held at baseline-captured or submission-staged."""

    def __init__(self, *, stage_submission: bool) -> None:
        super().__init__()
        self.stage_submission = stage_submission
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.start_count = 0
        self.execution_unwound_count = 0

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="pausable-in-process-owner",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="runner work remains inside the awaited execute task",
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

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="pausable-in-process-owner",
            disposition="stop_sent",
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
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self.start_count += 1
        self.release.clear()
        self.cancelled.clear()
        self.reached.clear()
        self.started.set()
        try:
            if self.stage_submission:
                Path(context.working_dir, "README.md").write_text(
                    "staged mutation awaiting manual pause\n"
                )
                await on_submit()
            self.reached.set()
            await self.release.wait()
        finally:
            self.execution_unwound_count += 1

    async def cancel(self) -> None:
        self.cancel_count += 1
        self.release.set()
        self.cancelled.set()


class CountingAgentFactory:
    """Real injected factory recorder for pre-spawn admission proofs."""

    def __init__(self, agent: PausableObservedAgent) -> None:
        self.agent = agent
        self.create_count = 0

    def create_runner(self, context: GraphDispatchContext) -> PausableObservedAgent:
        del context
        self.create_count += 1
        return self.agent


class _UnsupportedClosureAgent(SubmitAgent):
    def __init__(self) -> None:
        self.started = False

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=False,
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
        self.started = True
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


class _SingleAgentFactory:
    def __init__(self, agent: _UnsupportedClosureAgent) -> None:
        self.agent = agent
        self.create_count = 0

    def create_runner(self, context: GraphDispatchContext) -> _UnsupportedClosureAgent:
        del context
        self.create_count += 1
        return self.agent


class _LostCloseAckAgent(SubmitAgent):
    """Stages through the real callback, then loses the close-write ack."""

    def __init__(self) -> None:
        self.close_requests: list[RunnerExecutionCloseRequest] = []
        self.execution_count = 0

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="scripted-lost-close-ack",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning", reason="scripted in-process runner"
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

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_requests.append(request)
        raise OSError("close delivery acknowledgement lost")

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
        self.execution_count += 1
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


class RecordingProcessRegistry(RunnerOwnedProcessRegistry):
    """Production registry with an observable reservation count."""

    def __init__(self) -> None:
        super().__init__()
        self.reserve_count = 0

    def reserve(self, run_id: str, execution_id: str, cancellation: Any) -> None:
        self.reserve_count += 1
        super().reserve(run_id, execution_id, cancellation)


class RecordingGraphRunner:
    """Injected graph-driver callable that records actual admission."""

    def __init__(self) -> None:
        self.call_count = 0

    async def __call__(self, run_id: str) -> None:
        del run_id
        self.call_count += 1


class AdmissionSequence:
    """Return explicit admission decisions and record every durable recheck."""

    def __init__(self, decisions: tuple[bool, ...]) -> None:
        self.decisions = decisions
        self.calls: list[str] = []

    async def __call__(self, run_id: str) -> bool:
        self.calls.append(run_id)
        index = min(len(self.calls) - 1, len(self.decisions) - 1)
        return self.decisions[index]


class BrokenMetadataAgent:
    """A process-owning runner that violates one declared metadata invariant."""

    def __init__(self, behavior: str) -> None:
        self.behavior = behavior
        self.close_requested = asyncio.Event()
        self.execute_started = False

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name=f"broken-metadata-{self.behavior}",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process",
                reason="adversarial runner promises exact process metadata",
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=1,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_requested.set()
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="broken-metadata-test-turn",
            disposition="stop_sent",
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
        del context, on_checklist_update, on_submit, on_output, on_grade, on_escalation
        self.execute_started = True
        assert on_agent_metadata is not None
        if self.behavior == "invalid_metadata":
            await on_agent_metadata({"pid": "not-a-pid"})
        if self.behavior in {"invalid_metadata", "unreported"}:
            await self.close_requested.wait()
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        self.close_requested.set()


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-liveness",
            "name": "Graph liveness",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [{"id": "task-1", "title": "Task 1"}],
                }
            ],
        }
    )


async def _save_active_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
) -> None:
    run = create_run_from_routine(_routine(), repo_name="liveness-repo", source_branch="main")
    run.id = run_id
    run.status = RunStatus.DRAFT

    run.agent_runner_type = AgentRunnerType.CODEX_SERVER
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    await _seed_active_run(
        session_factory, run_id, FixedClock(), SequentialIds(), routine=_routine()
    )


async def _wait_until_unowned(consumer: SignalConsumer, run_id: str) -> None:
    while consumer.graph_driver_ownership(run_id).owned:
        await asyncio.sleep(0)


async def _wait_for_owner_count(
    registry: RunnerOwnedProcessRegistry,
    run_id: str,
    expected: int,
) -> None:
    while registry.run_owner_count(run_id) != expected:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_runtime_observation_read_is_latest_per_active_execution_not_global_tail(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-runtime-observation-tail.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "runtime-observation-tail"
    events = [
        EventV2Model(
            aggregate_id=run_id,
            event_type="graph_runner_runtime_observed",
            payload=json.dumps(
                {
                    "execution_id": "exec-old-active",
                    "state": "missing",
                    "timestamp": "2026-09-22T12:00:00+00:00",
                }
            ),
            timestamp="2026-09-22T12:00:00+00:00",
            version=1,
        )
    ]
    events.extend(
        EventV2Model(
            aggregate_id=run_id,
            event_type="graph_runner_runtime_observed",
            payload=json.dumps(
                {
                    "execution_id": "exec-noisy-active",
                    "state": "exact_identity_available",
                    "timestamp": f"2026-09-22T12:00:{index:02d}+00:00",
                }
            ),
            timestamp=f"2026-09-22T12:00:{index:02d}+00:00",
            version=index + 1,
        )
        for index in range(1, 46)
    )
    async with session_factory() as session:
        session.add_all(events)
        await session.commit()
        latest = await latest_runtime_observations(
            session,
            run_id,
            {"exec-old-active", "exec-noisy-active", "exec-without-observation"},
        )

    assert latest["exec-old-active"]["state"] == "missing"
    assert latest["exec-noisy-active"]["state"] == "exact_identity_available"
    assert "exec-without-observation" not in latest
    await engine.dispose()


@pytest.mark.asyncio
async def test_missing_graph_driver_rearms_then_pauses_through_signal_queue(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-liveness.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "active-orphaned-graph"
    invocations: list[str] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def silent_graph_runner(received_run_id: str) -> None:
        invocations.append(received_run_id)

    try:
        await _save_active_run(session_factory, run_id)
        for expected_attempt in range(1, 4):
            # Recreate the consumer every cycle: retry budget is durable and
            # cannot reset when the supervising process restarts.
            consumer = SignalConsumer(
                session_factory,
                create_service,
                graph_runner=silent_graph_runner,
                graph_reconcile_max_attempts=3,
            )
            result = await consumer.reconcile_graph_liveness_once()
            assert result.rearmed_run_ids == (run_id,)
            await _wait_until_unowned(consumer, run_id)
            async with session_factory() as session:
                durable = await GraphRuntimeSupervisionRepository(session).get(run_id)
            assert durable is not None
            assert durable.no_progress_attempts == expected_attempt
            assert durable.last_action == "missing_driver_rearmed"

        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=silent_graph_runner,
            graph_reconcile_max_attempts=3,
        )
        exhausted = await consumer.reconcile_graph_liveness_once()
        assert exhausted.pause_enqueued_run_ids == (run_id,)
        assert invocations == [run_id, run_id, run_id]

        async with session_factory() as session:
            stopping = await WorkflowService(session).get_run(run_id)
            stopping_view = await read_graph_lifecycle_view(session, run_id)
            rows = await session.execute(
                select(EventV2Model.event_type, EventV2Model.payload)
                .where(EventV2Model.aggregate_id == run_id)
                .order_by(EventV2Model.position)
            )
            events = [(event_type, json.loads(payload)) for event_type, payload in rows]
        assert stopping.status == RunStatus.DRAFT
        assert stopping_view.status == "stopping"
        assert any(
            event_type == "signal_enqueued"
            and payload["signal_type"] == "pause"
            and payload["payload"]["reason"] == "graph_driver_liveness_exhausted"
            for event_type, payload in events
        )

        await consumer._process_run(run_id)
        async with session_factory() as session:
            paused = await WorkflowService(session).get_run(run_id)
            paused_view = await read_graph_lifecycle_view(session, run_id)
        assert paused.status == RunStatus.DRAFT
        assert paused_view.status == "paused"
        assert any(
            event_type == "signal_enqueued"
            and "3 bounded reconciliation attempts" in payload["payload"].get("error_detail", "")
            for event_type, payload in events
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owned_task_liveness_does_not_reset_durable_no_progress_budget(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-liveness-owned-budget.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "active-owned-without-progress"
    release = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def silent_runner(_run_id: str) -> None:
        return

    async def held_runner(_run_id: str) -> None:
        await release.wait()

    try:
        await _save_active_run(session_factory, run_id)
        first_consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=silent_runner,
        )
        first = await first_consumer.reconcile_graph_liveness_once()
        assert first.rearmed_run_ids == (run_id,)
        await _wait_until_unowned(first_consumer, run_id)

        restarted_consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=held_runner,
        )
        assert await restarted_consumer.arm_graph_run(run_id) is True
        await asyncio.sleep(0)
        owned = await restarted_consumer.reconcile_graph_liveness_once()

        assert owned.already_owned == 1
        assert owned.rearmed_run_ids == ()
        async with session_factory() as session:
            durable = await GraphRuntimeSupervisionRepository(session).get(run_id)
        assert durable is not None
        assert durable.no_progress_attempts == 1
        assert durable.last_action == "observed"
    finally:
        release.set()
        if "restarted_consumer" in locals():
            await restarted_consumer._quiesce_graph_run(run_id)
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_owned_driver_with_expired_baseline_execution_is_quiesced_and_rearmed(
    tmp_path: Path,
) -> None:
    """An owned outer task cannot hide an expired baseline-captured runner."""
    engine = create_engine(tmp_path / "graph-liveness-owned-expired.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-owned-expired"
    _init_repo(repo)
    run_id = "owned-expired-baseline"
    graph_clock = FixedClock()
    ids = SequentialIds()
    agent = PausableObservedAgent(stage_submission=False)
    process_registry = RunnerOwnedProcessRegistry()
    held_driver_release = asyncio.Event()
    driver_starts: list[str] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def held_driver(received_run_id: str) -> None:
        driver_starts.append(received_run_id)
        await held_driver_release.wait()

    try:
        await _create_graph_run(
            session_factory,
            _graph_routine(),
            run_id=run_id,
            repo=repo,
            config={
                "graph_execution_budget": {
                    "max_runner_starts": 8,
                    "max_execution_wall_seconds": 180,
                }
            },
        )
        controller = await _seed_active_run(
            session_factory, run_id, graph_clock, ids, routine=_graph_routine()
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            GraphAgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-owned-expired"),
            process_registry=process_registry,
            utcnow=graph_clock.now,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, graph_clock)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        await dispatcher.dispatch_pending()
        await agent.started.wait()
        projection = await controller.read_projection(run_id)
        (attempt,) = execution_attempts_view(projection).values()
        assert attempt.state == "baseline_captured"
        assert attempt.execution_budget_seconds == 180
        # Expire the configured deadline while the runner still owns a live lease.
        graph_clock.advance(180)
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=held_driver,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
            liveness_clock=graph_clock,
        )
        assert await consumer.arm_graph_run(run_id) is True
        await asyncio.sleep(0)

        reconciled = await consumer.reconcile_graph_liveness_once()

        assert reconciled.already_owned == 0
        assert reconciled.rearmed_run_ids == (run_id,)
        assert driver_starts == [run_id, run_id]
        async with session_factory() as session:
            durable = await GraphRuntimeSupervisionRepository(session).get(run_id)
        assert durable is not None
        assert durable.last_action == "execution_budget_exhausted_rearmed"
        assert durable.no_progress_attempts == 1
        assert durable.active_lease_count == 1
        assert durable.expired_lease_count == 0
        assert durable.stalled_execution_id is not None
        assert durable.root_error is not None
        assert "canonical pre-submit budget" in durable.root_error
        events = await _events(session_factory, run_id)
        assert sum(event.event_type == "runner_execution_budget_exhausted" for event in events) == 1
        assert not any(event.event_type == "agent_died" for event in events)
        assert agent.execution_unwound_count == 1
    finally:
        held_driver_release.set()
        if "consumer" in locals():
            await consumer._quiesce_graph_run(run_id)
        agent.release.set()
        if "executor" in locals():
            await executor.wait_for_all()
        await engine.dispose()


@pytest.mark.asyncio
async def test_manual_pause_joins_staged_in_process_owner_before_recovery(
    tmp_path: Path,
) -> None:
    """STOPPING remains visible until child, task, owner, and lease are gone."""
    engine = create_engine(tmp_path / "graph-manual-pause.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-manual-pause"
    _init_repo(repo)
    run_id = "manual-pause"
    graph_clock = FixedClock()
    ids = SequentialIds()
    agent = PausableObservedAgent(stage_submission=True)
    process_registry = RunnerOwnedProcessRegistry()
    executors: list[GraphDispatchExecutor] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def active_admission(received_run_id: str) -> bool:
        async with session_factory() as session:
            view = await read_graph_lifecycle_view(session, received_run_id)
        return view.run_state == "active" and not view.pending_stop

    def runtime_builder(
        sf: async_sessionmaker[AsyncSession],
        clock: FixedClock,
        id_gen: SequentialIds,
        *,
        worktree_path: Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, object] | None = None,
        artifact_store: FilesystemArtifactStore,
        process_registry: RunnerOwnedProcessRegistry,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del worktree_path, runner_type, runner_config
        controller = GraphController(sf, clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sf,
            controller,
            GraphAgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=artifact_store,
            process_registry=process_registry,
            agent_dispatch_admission=active_admission,
            runner_health_interval=30.0,
            utcnow=clock.now,
        )
        executors.append(executor)
        return controller, executor

    try:
        await _create_graph_run(session_factory, _graph_routine(), run_id=run_id, repo=repo)
        driver = GraphRunDriver(
            session_factory,
            create_service,
            clock=graph_clock,
            id_gen=ids,
            runtime_builder=runtime_builder,
            process_registry=process_registry,
        )
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=driver.run,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
            liveness_clock=graph_clock,
        )
        async with session_factory() as session:
            await GraphRunLifecycleService(session).start_run(run_id)
        await consumer._process_run(run_id)
        await agent.reached.wait()
        projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        execution_id, attempt = next(iter(execution_attempts_view(projection).items()))
        assert attempt.state == "submission_staged"
        assert process_registry.has_run_owners(run_id) is True
        assert agent.process is None
        assert agent.execution_unwound_count == 0

        async with session_factory() as session:
            stopping = await GraphRunLifecycleService(session).pause_run(
                run_id,
                reason="manual_pause",
            )
        assert stopping.status == RunStatus.DRAFT
        async with session_factory() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == "stopping"
        assert process_registry.has_run_owners(run_id) is True

        stop_controller = GraphController(session_factory, graph_clock, ids, auto_dispatch=False)
        pending_stop_write = await stop_controller.handle_command(
            run_id,
            await stop_controller.current_position(run_id),
            "schedule_tick",
        )
        assert pending_stop_write.events == []

        await consumer._process_run(run_id)

        async with session_factory() as session:
            paused = await WorkflowService(session).get_run(run_id)
            paused_view = await read_graph_lifecycle_view(session, run_id)
        assert paused.status == RunStatus.DRAFT
        assert paused_view.status == "paused"
        assert consumer.graph_driver_ownership(run_id).owned is False
        assert process_registry.has_run_owners(run_id) is False
        assert agent.execution_unwound_count == 1

        projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        recovery_request = next(
            event
            for event in await _events(session_factory, run_id)
            if event.event_type == "runner_recovery_requested"
        )
        assert recovery_request.payload["retry_after_recovery"] is True
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        recovered = execution_attempts_view(projection)[execution_id]
        assert recovered.state == "recovered"
        assert recovered.recovery_reason == "cancelled"
        assert recovered.retry_after_recovery is True

        for executor in executors:
            await OutboxDispatcher(session_factory, executor, graph_clock).dispatch_pending(
                run_id=run_id
            )
        restarted = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=driver.run,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
            liveness_clock=graph_clock,
        )
        assert (await restarted.reconcile_graph_liveness_once()).graph_runs == 0
        assert process_registry.has_run_owners(run_id) is False
        assert agent.cancel_count == 1

        async with session_factory() as session:
            resume_source = await GraphRunLifecycleService(session).resume_run(run_id)
        assert resume_source.status == RunStatus.DRAFT
        await restarted._process_run(run_id)
        await _wait_for_owner_count(process_registry, run_id, 1)
        while agent.start_count != 2:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(agent.reached.wait(), timeout=5)
        assert agent.start_count == 2
        assert process_registry.run_owner_count(run_id) == 1
        resumed_projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        assert run_state(resumed_projection) == "active"
        assert (
            sum(lease.state == "active" for lease in leases_view(resumed_projection).values()) == 1
        )

        async with session_factory() as session:
            await GraphRunLifecycleService(session).pause_run(
                run_id, reason="resume_proof_complete"
            )
        await restarted._process_run(run_id)
        await _wait_for_owner_count(process_registry, run_id, 0)
        async with session_factory() as session:
            repaused = await WorkflowService(session).get_run(run_id)
            repaused_view = await read_graph_lifecycle_view(session, run_id)
        assert repaused.status == RunStatus.DRAFT
        assert repaused_view.status == "paused"
        repaused_projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        assert run_state(repaused_projection) == "paused"
        assert restarted.graph_driver_ownership(run_id).owned is False
        async with asyncio.timeout(5):
            while agent.execution_unwound_count < agent.start_count:
                await asyncio.sleep(0.01)
        assert agent.execution_unwound_count == agent.start_count
    finally:
        agent.release.set()
        for executor in executors:
            executor.cancel_all()
            await executor.wait_for_all()
        await engine.dispose()


async def _exercise_manual_cancel_recovery(tmp_path: Path, *, stage_submission: bool) -> None:
    """A public cancel cannot become terminal while a real runner still owns work."""
    suffix = "staged" if stage_submission else "baseline"
    engine = create_engine(tmp_path / f"graph-manual-cancel-{suffix}.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / f"repo-manual-cancel-{suffix}"
    _init_repo(repo)
    run_id = f"manual-cancel-{suffix}"
    graph_clock = FixedClock()
    ids = SequentialIds()
    agent = PausableObservedAgent(stage_submission=stage_submission)
    process_registry = RunnerOwnedProcessRegistry()
    executors: list[GraphDispatchExecutor] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def active_admission(received_run_id: str) -> bool:
        async with session_factory() as session:
            view = await read_graph_lifecycle_view(session, received_run_id)
        return view.run_state == "active" and not view.pending_stop

    def runtime_builder(
        sf: async_sessionmaker[AsyncSession],
        clock: FixedClock,
        id_gen: SequentialIds,
        *,
        worktree_path: Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, object] | None = None,
        artifact_store: FilesystemArtifactStore,
        process_registry: RunnerOwnedProcessRegistry,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del worktree_path, runner_type, runner_config
        controller = GraphController(sf, clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sf,
            controller,
            GraphAgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=artifact_store,
            process_registry=process_registry,
            agent_dispatch_admission=active_admission,
            runner_health_interval=30.0,
            utcnow=clock.now,
        )
        executors.append(executor)
        return controller, executor

    try:
        await _create_graph_run(session_factory, _graph_routine(), run_id=run_id, repo=repo)
        driver = GraphRunDriver(
            session_factory,
            create_service,
            clock=graph_clock,
            id_gen=ids,
            runtime_builder=runtime_builder,
            process_registry=process_registry,
        )
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=driver.run,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
            liveness_clock=graph_clock,
        )
        async with session_factory() as session:
            await GraphRunLifecycleService(session).start_run(run_id)
        await consumer._process_run(run_id)
        await agent.reached.wait()
        projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        execution_id, attempt = next(iter(execution_attempts_view(projection).items()))
        assert attempt.state == ("submission_staged" if stage_submission else "baseline_captured")
        assert process_registry.run_owner_count(run_id) == 1
        assert agent.process is None
        assert agent.execution_unwound_count == 0

        async with session_factory() as session:
            stopping = await GraphRunLifecycleService(session).cancel_run(
                run_id,
                reason="manual_cancel",
            )
        assert stopping.status == RunStatus.DRAFT
        async with session_factory() as session:
            assert (await read_graph_lifecycle_view(session, run_id)).status == "stopping"
        assert process_registry.run_owner_count(run_id) == 1

        await consumer._process_run(run_id)

        async with session_factory() as session:
            cancelled = await WorkflowService(session).get_run(run_id)
            cancelled_view = await read_graph_lifecycle_view(session, run_id)
        graph_events = await _events(session_factory, run_id)
        assert cancelled.status == RunStatus.DRAFT
        assert cancelled_view.status == "cancelled"
        assert consumer.graph_driver_ownership(run_id).owned is False
        assert process_registry.run_owner_count(run_id) == 0
        assert agent.execution_unwound_count == 1

        projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(run_id)
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        recovered = execution_attempts_view(projection)[execution_id]
        assert recovered.state == "recovered"
        assert recovered.recovery_reason == "cancelled"

        recovery_requested = next(
            event.position
            for event in graph_events
            if event.event_type == "runner_recovery_requested"
        )
        recovery_completed = next(
            event.position
            for event in graph_events
            if event.event_type == "runner_recovery_completed"
        )
        graph_cancelled = next(
            event.position
            for event in graph_events
            if event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "cancelled"
        )
        assert recovery_requested < recovery_completed < graph_cancelled
        forbidden_between_recovery_and_cancel = [
            event
            for event in graph_events
            if recovery_completed < event.position < graph_cancelled
            and (
                event.event_type in {"runtime_retry_scheduled", "lease_granted"}
                or (
                    event.event_type == "node_state_changed"
                    and event.payload.get("new_state") == "ready"
                )
            )
        ]
        assert forbidden_between_recovery_and_cancel == []
        assert agent.cancel_count == 1
    finally:
        agent.release.set()
        for executor in executors:
            executor.cancel_all()
            await executor.wait_for_all()
        await engine.dispose()


@pytest.mark.asyncio
async def test_manual_cancel_orders_recovery_before_graph_and_workflow_terminal(
    tmp_path: Path,
) -> None:
    await _exercise_manual_cancel_recovery(tmp_path, stage_submission=False)


@pytest.mark.asyncio
async def test_manual_cancel_joins_staged_in_process_owner_before_terminal_state(
    tmp_path: Path,
) -> None:
    await _exercise_manual_cancel_recovery(tmp_path, stage_submission=True)


async def test_manual_pause_isolated_to_exact_run_owner_and_lease(tmp_path: Path) -> None:
    """Pausing one run recovers its own runner and cannot touch another run's real child."""
    engine = create_engine(tmp_path / "graph-pause-cross-run.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    graph_clock = FixedClock()
    ids = SequentialIds()
    process_registry = RunnerOwnedProcessRegistry()
    run_ids = ("pause-isolation-a", "pause-isolation-b")
    repos = {run_id: tmp_path / f"repo-{run_id}" for run_id in run_ids}
    agents = {run_id: PausableObservedAgent(stage_submission=False) for run_id in run_ids}
    executors: list[GraphDispatchExecutor] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def active_admission(received_run_id: str) -> bool:
        async with session_factory() as session:
            view = await read_graph_lifecycle_view(session, received_run_id)
        return view.run_state == "active" and not view.pending_stop

    def runtime_builder(
        sf: async_sessionmaker[AsyncSession],
        clock: FixedClock,
        id_gen: SequentialIds,
        *,
        worktree_path: Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, object] | None = None,
        artifact_store: FilesystemArtifactStore,
        process_registry: RunnerOwnedProcessRegistry,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        run_id = next(candidate for candidate, repo in repos.items() if repo == worktree_path)
        controller = GraphController(sf, clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sf,
            controller,
            GraphAgentFactory({"worker": agents[run_id], "verifier": GradingAgent("A")}),
            worktree_path=worktree_path,
            artifact_store=artifact_store,
            process_registry=process_registry,
            agent_dispatch_admission=active_admission,
            runner_health_interval=30.0,
        )
        executors.append(executor)
        return controller, executor

    try:
        for run_id in run_ids:
            _init_repo(repos[run_id])
            await _create_graph_run(
                session_factory,
                _graph_routine(),
                run_id=run_id,
                repo=repos[run_id],
            )
        driver = GraphRunDriver(
            session_factory,
            create_service,
            clock=graph_clock,
            id_gen=ids,
            runtime_builder=runtime_builder,
            process_registry=process_registry,
        )
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=driver.run,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
            liveness_clock=graph_clock,
        )
        for run_id in run_ids:
            async with session_factory() as session:
                await GraphRunLifecycleService(session).start_run(run_id)
            await consumer._process_run(run_id)
            await agents[run_id].reached.wait()
        assert all(process_registry.run_owner_count(run_id) == 1 for run_id in run_ids)

        paused_run, unaffected_run = run_ids
        unaffected_agent = agents[unaffected_run]
        async with session_factory() as session:
            await GraphRunLifecycleService(session).pause_run(paused_run, reason="manual_pause")
        await consumer._process_run(paused_run)

        async with session_factory() as session:
            paused = await WorkflowService(session).get_run(paused_run)
            unaffected = await WorkflowService(session).get_run(unaffected_run)
            paused_view = await read_graph_lifecycle_view(session, paused_run)
            unaffected_view = await read_graph_lifecycle_view(session, unaffected_run)
        assert paused.status == RunStatus.DRAFT
        assert unaffected.status == RunStatus.DRAFT
        assert paused_view.status == "paused"
        assert unaffected_view.status == "active"
        assert process_registry.run_owner_count(paused_run) == 0
        assert process_registry.run_owner_count(unaffected_run) == 1
        assert consumer.graph_driver_ownership(paused_run).owned is False
        assert consumer.graph_driver_ownership(unaffected_run).owned is True
        assert unaffected_agent.cancel_count == 0
        assert unaffected_agent.execution_unwound_count == 0
        assert agents[paused_run].execution_unwound_count == 1
        paused_projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(paused_run)
        assert all(lease.state != "active" for lease in leases_view(paused_projection).values())
        (recovered,) = execution_attempts_view(paused_projection).values()
        assert recovered.state == "recovered"
        assert recovered.recovery_reason == "cancelled"
        assert recovered.retry_after_recovery is True
        unaffected_projection = await GraphController(
            session_factory, graph_clock, ids, auto_dispatch=False
        ).read_projection(unaffected_run)
        assert (
            sum(lease.state == "active" for lease in leases_view(unaffected_projection).values())
            == 1
        )
        assert all(
            attempt.state == "baseline_captured"
            for attempt in execution_attempts_view(unaffected_projection).values()
        )

        async with session_factory() as session:
            await GraphRunLifecycleService(session).pause_run(
                unaffected_run,
                reason="isolation_proof_complete",
            )
        await consumer._process_run(unaffected_run)
        assert process_registry.run_owner_count(unaffected_run) == 0
        assert unaffected_agent.execution_unwound_count == 1
    finally:
        for executor in executors:
            executor.cancel_all()
            await executor.wait_for_all()
        await engine.dispose()


async def test_inactive_graph_run_is_rejected_before_consumer_arm(tmp_path: Path) -> None:
    """The consumer never creates a driver task for a durable inactive row."""
    engine = create_engine(tmp_path / "graph-inactive-arm.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "inactive-before-arm"
    run = create_run_from_routine(
        _routine(),
        repo_name="inactive-arm-repo",
        source_branch="main",
    )
    run.id = run_id
    run.status = RunStatus.PAUSED

    runner = RecordingGraphRunner()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    try:
        async with session_factory() as session:
            await persist_run_fixture(session, run)
            await session.commit()
        consumer = SignalConsumer(session_factory, create_service, graph_runner=runner)
        assert await consumer.arm_graph_run(run_id) is False
        await asyncio.sleep(0)
        assert runner.call_count == 0
        assert consumer.graph_driver_ownership(run_id).owned is False
    finally:
        await engine.dispose()


async def _exercise_inactive_dispatch_rejection(
    tmp_path: Path,
    *,
    decisions: tuple[bool, ...],
    expected_reservations: int,
    expected_checks: int,
) -> None:
    """Admission is rechecked before reserve and after reserve, before spawn."""
    suffix = "before-reserve" if not decisions[0] else "after-reserve"
    engine = create_engine(tmp_path / f"graph-inactive-dispatch-{suffix}.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / f"repo-inactive-dispatch-{suffix}"
    _init_repo(repo)
    graph_clock = FixedClock()
    ids = SequentialIds()
    run_id = f"inactive-dispatch-{suffix}"
    agent = PausableObservedAgent(stage_submission=False)
    factory = CountingAgentFactory(agent)
    registry = RecordingProcessRegistry()
    admission = AdmissionSequence(decisions)

    try:
        controller = await _seed_active_run(session_factory, run_id, graph_clock, ids)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            factory,
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / f"artifacts-{suffix}"),
            process_registry=registry,
            agent_dispatch_admission=admission,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, graph_clock)
        completed = await dispatcher.dispatch_pending(run_id=run_id)
        await executor.wait_for_all()

        assert [item.kind for item in completed] == ["agent_dispatch"]
        assert len(admission.calls) == expected_checks
        assert admission.calls == [run_id] * expected_checks
        assert registry.reserve_count == expected_reservations
        assert registry.run_owner_count(run_id) == 0
        assert factory.create_count == 0
        assert agent.start_count == 0
        assert agent.process is None
        graph_events = await _events(session_factory, run_id)
        assert not any(
            event.event_type
            in {
                "runner_baseline_captured",
                "runner_recovery_requested",
                "runtime_retry_scheduled",
            }
            for event in graph_events
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_missing_close_capability_fails_preflight_before_runner_work(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-missing-close-capability.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-missing-close-capability"
    _init_repo(repo)
    run_id = "missing-close-capability"
    graph_clock = FixedClock()
    ids = SequentialIds()
    agent = _UnsupportedClosureAgent()
    factory = _SingleAgentFactory(agent)

    try:
        controller = await _seed_active_run(session_factory, run_id, graph_clock, ids)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            factory,
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "missing-close-artifacts"),
            utcnow=graph_clock.now,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, graph_clock)
        completed = await dispatcher.dispatch_pending(run_id=run_id)
        await executor.wait_for_all()

        events = await _events(session_factory, run_id)
        assert factory.create_count == 1
        assert agent.started is False
        dispatch = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
        assert len(completed) == 1
        assert completed[0].event_id == dispatch.event_id
        assert completed[0].status == "completed"
        assert completed[0].attempts == 1
        failures = [
            FailureRecord.model_validate(event.payload)
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        assert len(failures) == 1
        reason = "selected graph runner does not implement staged execution closure"
        assert failures[0].value.model_dump(exclude_none=True) == {
            "failed_node_id": dispatch.payload["node_id"],
            "phase": "dispatch",
            "failure_class": "invalid_plan_failure",
            "error_class": "invalid_execution_contract",
            "retryable": False,
            "lease_id": dispatch.payload["lease_id"],
            "lease_generation": dispatch.payload["generation"],
            "execution_id": dispatch.payload["execution_id"],
            "reason": reason,
        }
        assert not any(
            event.event_type
            in {
                "agent_died",
                "runtime_retry_scheduled",
                "runner_baseline_recorded",
                "runner_baseline_captured",
                "runner_recovery_requested",
            }
            for event in events
        )
        projection = await controller.read_projection(run_id)
        assert not execution_attempts_view(projection)
        assert node_states_view(projection)[str(dispatch.payload["node_id"])] == "failed"
        assert leases_view(projection)[str(dispatch.payload["lease_id"])].state == "revoked"
        async with session_factory() as session:
            lifecycle = await read_graph_lifecycle_view(session, run_id)
        assert lifecycle.last_error == reason
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lost_close_ack_restores_staged_attempt_without_finalization(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-lost-close-ack.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-lost-close-ack"
    _init_repo(repo)
    run_id = "lost-close-ack"
    graph_clock = FixedClock()
    ids = SequentialIds()
    agent = _LostCloseAckAgent()

    try:
        await _create_graph_run(
            session_factory,
            _graph_routine(),
            run_id=run_id,
            repo=repo,
        )
        controller = await _seed_active_run(
            session_factory, run_id, graph_clock, ids, routine=_graph_routine()
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            GraphAgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "lost-close-ack-artifacts"),
            utcnow=graph_clock.now,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, graph_clock)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        await dispatcher.dispatch_pending(run_id=run_id)
        await executor.wait_for_all()

        projection = await controller.read_projection(run_id)
        attempt = next(iter(execution_attempts_view(projection).values()))
        events = await _events(session_factory, run_id)
        assert attempt.state == "recovered"
        assert attempt.close_request_id is not None
        assert [request.close_request_id for request in agent.close_requests] == [
            attempt.close_request_id
        ]
        assert agent.execution_count == 1
        assert any(
            event.event_type == "runner_recovery_requested"
            and event.payload.get("execution_id") == attempt.execution_id
            for event in events
        )
        requested = next(
            event for event in events if event.event_type == "runner_recovery_requested"
        )
        completed = next(
            event for event in events if event.event_type == "runner_recovery_completed"
        )
        assert requested.position < completed.position
        assert not any(
            event.event_type in {"runner_completion_witnessed", "runner_execution_finalized"}
            and event.payload.get("execution_id") == attempt.execution_id
            for event in events
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_inactive_dispatch_is_rejected_before_runner_spawn(tmp_path: Path) -> None:
    await _exercise_inactive_dispatch_rejection(
        tmp_path, decisions=(False,), expected_reservations=0, expected_checks=1
    )


@pytest.mark.asyncio
async def test_inactive_dispatch_is_rejected_after_reserve_before_runner_spawn(
    tmp_path: Path,
) -> None:
    await _exercise_inactive_dispatch_rejection(
        tmp_path, decisions=(True, True, False), expected_reservations=1, expected_checks=3
    )


async def test_quiescence_failure_keeps_stop_visible_and_signal_retryable(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-quiescence-retry.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "graph-quiescence-retry"
    driver_started = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def graph_runner(_run_id: str) -> None:
        driver_started.set()
        await asyncio.Event().wait()

    async def exact_owner_quiescer(
        _run_id: str,
        _runner_loss: bool,
        _retry_after_recovery: bool,
    ) -> None:
        return None

    drain_attempts = 0

    async def fail_once_drainer(
        _run_id: str,
        _reason: str,
        _retry_after_recovery: bool,
    ) -> None:
        nonlocal drain_attempts
        drain_attempts += 1
        if drain_attempts == 1:
            raise RuntimeError("injected durable recovery drain failure")

    try:
        await _save_active_run(session_factory, run_id)
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=graph_runner,
            graph_execution_quiescer=exact_owner_quiescer,
            graph_safe_effect_drainer=fail_once_drainer,
            graph_owner_checker=lambda _run_id: False,
        )
        assert await consumer.arm_graph_run(run_id) is True
        await driver_started.wait()
        async with session_factory() as session:
            stopping = await GraphRunLifecycleService(session).pause_run(
                run_id, reason="manual_pause"
            )
            stopping_view = await read_graph_lifecycle_view(session, run_id)
        assert stopping.status == RunStatus.DRAFT
        assert stopping_view.status == "stopping"

        await consumer._process_run(run_id)
        async with session_factory() as session:
            failed_stop = await WorkflowService(session).get_run(run_id)
            failed_view = await read_graph_lifecycle_view(session, run_id)
            processed_before_retry = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_processed",
                    )
                )
            )
        assert failed_stop.status == RunStatus.DRAFT
        assert failed_view.status == "stopping"
        assert "durable recovery drain failure" in (failed_view.last_error or "")
        assert len(processed_before_retry) == 1

        await consumer._retry_blocked_graph_obligations_once()
        async with session_factory() as session:
            paused = await WorkflowService(session).get_run(run_id)
            paused_view = await read_graph_lifecycle_view(session, run_id)
            processed_after_retry = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_processed",
                    )
                )
            )
        assert paused.status == RunStatus.DRAFT
        assert paused_view.status == "paused"
        assert drain_attempts == 2
        assert len(processed_after_retry) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reaped_reported_host_root_is_recoverable_after_crash(
    tmp_path: Path,
) -> None:
    """A real prior PID observation cannot prove a detached writer is gone."""
    engine = create_engine(tmp_path / "graph-runner-child-loss.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-runner-child-loss"
    _init_repo(repo)
    run_id = "runner-child-loss"
    graph_clock = FixedClock()
    ids = SequentialIds()
    marker = tmp_path / "detached-child-writes.txt"
    writer_pid_path = tmp_path / "detached-child.pid"
    root: asyncio.subprocess.Process | None = None
    writer_identity = None
    try:
        await _create_graph_run(session_factory, _graph_routine(), run_id=run_id, repo=repo)
        controller = await _seed_active_run(
            session_factory, run_id, graph_clock, ids, routine=_graph_routine()
        )
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        projection = await controller.read_projection(run_id)
        lease = next(lease for lease in leases_view(projection).values() if lease.state == "active")
        execution_id = "reaped-root-with-detached-writer"

        writer_code = (
            "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
            "p=pathlib.Path(sys.argv[2]);\nwhile True:\n"
            " p.open('a', buffering=1).write('write\\n'); time.sleep(.01)"
        )
        # Keep the root alive until the test has sampled its process identity.
        root_code = (
            "import subprocess,sys; sys.stdin.buffer.read(); "
            "subprocess.Popen([sys.executable,'-c',sys.argv[1],"
            "sys.argv[2],sys.argv[3]], start_new_session=True, stdin=subprocess.DEVNULL,"
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        )
        root = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            root_code,
            writer_code,
            str(writer_pid_path),
            str(marker),
            stdin=asyncio.subprocess.PIPE,
        )
        root_identity = read_runner_process_identity(root.pid)
        assert root_identity is not None
        assert root.stdin is not None
        root.stdin.close()
        await asyncio.wait_for(root.wait(), timeout=5)
        async with asyncio.timeout(5):
            while not writer_pid_path.exists() or not marker.exists():
                await asyncio.sleep(0.01)
        writer_identity = read_runner_process_identity(int(writer_pid_path.read_text()))
        assert writer_identity is not None

        async with session_factory() as session:
            await create_wired_event_store_v2(session).append(
                GraphRunnerRuntimeObserved(
                    timestamp=graph_clock.now(),
                    run_id=run_id,
                    node_id=lease.node_id,
                    execution_id=execution_id,
                    lease_id=lease.lease_id,
                    lease_generation=lease.generation,
                    runner_type="historical-cli-subprocess",
                    state="exact_identity_available",
                    pid=root_identity.pid,
                    process_create_time=root_identity.create_time,
                    command_sha256=root_identity.command_sha256,
                    reason="root identity was sampled while the actual disposable root was live",
                )
            )
            await commit_with_event_outbox(session)

        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            GraphAgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-child-loss"),
        )
        # The reported runner process is gone, so the runner is dead and its
        # work may be recovered. The descendant that detached into its own
        # session before the crash is outside the runner contract.
        await executor._ensure_previous_writer_gone(run_id, execution_id)
        assert not any(
            event.event_type
            in {
                "runner_recovery_completed",
                "runner_completion_witnessed",
                "runner_execution_finalized",
            }
            for event in await _events(session_factory, run_id)
        )
    finally:
        if writer_identity is None and writer_pid_path.exists():
            writer_identity = read_runner_process_identity(int(writer_pid_path.read_text()))
        if writer_identity is not None:
            signal_exact_runner_process(writer_identity, force=True)
        if root is not None:
            if root.returncode is None:
                root.kill()
            await root.wait()
        await engine.dispose()


@pytest.mark.asyncio
async def test_liveness_reconciliation_is_bounded_keyset_for_all_graph_rows(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-liveness-bounded.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    invoked: list[str] = []
    release = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def held_graph_runner(run_id: str) -> None:
        invoked.append(run_id)
        await release.wait()

    try:
        await _save_active_run(session_factory, "a-graph")
        await _save_active_run(session_factory, "b-graph")
        await _save_active_run(session_factory, "c-graph")
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=held_graph_runner,
            graph_reconcile_batch_size=1,
        )

        first = await consumer.reconcile_graph_liveness_once()
        second = await consumer.reconcile_graph_liveness_once()
        third = await consumer.reconcile_graph_liveness_once()
        await asyncio.sleep(0)

        assert first.scanned == second.scanned == third.scanned == 1
        assert first.rearmed_run_ids == ("a-graph",)
        assert second.rearmed_run_ids == ("b-graph",)
        assert third.rearmed_run_ids == ("c-graph",)
        assert invoked == ["a-graph", "b-graph", "c-graph"]
        assert consumer.graph_driver_ownership("a-graph").owned is True
        assert consumer.graph_driver_ownership("b-graph").owned is True
        assert consumer.graph_driver_ownership("c-graph").owned is True
    finally:
        release.set()
        await asyncio.sleep(0)
        await engine.dispose()


@pytest.mark.asyncio
async def test_started_consumer_periodically_converges_orphan_to_observable_pause(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "graph-liveness-periodic.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    run_id = "periodic-orphaned-graph"

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def silent_graph_runner(_run_id: str) -> None:
        return

    consumer = SignalConsumer(
        session_factory,
        create_service,
        poll_interval=0.001,
        graph_runner=silent_graph_runner,
        graph_reconcile_interval=0.001,
        graph_reconcile_max_attempts=2,
    )
    try:
        await _save_active_run(session_factory, run_id)
        await consumer.start()
        while True:
            async with session_factory() as session:
                run = await WorkflowService(session).get_run(run_id)
                view = await read_graph_lifecycle_view(session, run_id)
            if view.status == "paused":
                break
            await asyncio.sleep(0.005)

        assert run.status == RunStatus.DRAFT
        async with session_factory() as session:
            rows = await session.execute(
                select(EventV2Model.payload).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_enqueued",
                )
            )
            signals = [json.loads(payload) for payload in rows.scalars()]
        assert any(
            signal.get("signal_type") == "pause"
            and "2 bounded reconciliation attempts"
            in signal.get("payload", {}).get("error_detail", "")
            for signal in signals
        )
        assert consumer.graph_driver_ownership(run_id).owned is False
    finally:
        await consumer.stop()
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_reconciliation_rearms_real_driver_and_quarantines_ambiguous_execution(
    tmp_path: Path,
) -> None:
    """The periodic primitive reaches the real driver recovery path, not a proxy."""
    engine = create_engine(tmp_path / "graph-liveness-real-driver.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-real-driver"
    _init_repo(repo)
    run_id = "runtime-orphaned-lease"
    dispatch_order: list[str] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    try:
        await _create_graph_run(
            session_factory,
            _graph_routine(),
            run_id=run_id,
            repo=repo,
        )
        await _seed_active_worker_lease(session_factory, run_id=run_id)
        driver = _build_driver(
            session_factory,
            repo=repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=dispatch_order,
        )

        async def graph_runner(received_run_id: str) -> None:
            await driver.run(received_run_id)

        process_registry = RunnerOwnedProcessRegistry()
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=graph_runner,
            graph_execution_quiescence_preparer=process_registry.prepare_run_quiescence,
            graph_execution_quiescer=process_registry.quiesce_run,
            graph_safe_effect_drainer=driver.quiesce_run,
            graph_owner_checker=process_registry.has_run_owners,
        )
        result = await consumer.reconcile_graph_liveness_once()
        assert result.rearmed_run_ids == (run_id,)
        await _wait_until_unowned(consumer, run_id)
        await consumer._process_run(run_id)

        events = await _events(session_factory, run_id)
        async with session_factory() as session:
            run = await WorkflowService(session).get_run(run_id)
            view = await read_graph_lifecycle_view(session, run_id)
        assert run.status == RunStatus.DRAFT
        assert view.status == "stopping"
        assert view.pending_stop
        projection = await GraphController(
            session_factory, FixedClock(), SequentialIds(), auto_dispatch=False
        ).read_projection(run_id)
        assert any(lease.state == "active" for lease in leases_view(projection).values())
        assert not any(
            event.event_type in {"lease_revoked", "agent_died", "runtime_retry_scheduled"}
            for event in events
        )
        assert "ownership evidence" in (view.last_error or "")
        assert dispatch_order == []
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_cancelled_redelivery_waiter_does_not_revoke_ambiguous_prior_dispatch(
    tmp_path: Path,
) -> None:
    class ObservedLock(asyncio.Lock):
        def __init__(self) -> None:
            super().__init__()
            self.waiting = asyncio.Event()

        async def acquire(self) -> bool:
            self.waiting.set()
            return await super().acquire()

    engine = create_engine(tmp_path / "ambiguous-cancelled-waiter.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "ambiguous-cancelled-waiter"
    _init_repo(repo)
    run_id = "ambiguous-cancelled-waiter"
    worktree_lock = ObservedLock()
    await worktree_lock.acquire()
    worktree_lock.waiting.clear()
    try:
        await _create_graph_run(session_factory, _graph_routine(), run_id=run_id, repo=repo)
        await _seed_active_worker_lease(session_factory, run_id=run_id)
        controller = GraphController(
            session_factory, FixedClock(), SequentialIds(), auto_dispatch=False
        )
        projection = await controller.read_projection(run_id)
        lease = next(lease for lease in leases_view(projection).values() if lease.state == "active")
        assert (
            lease.node_id is not None
            and lease.execution_id is not None
            and lease.generation is not None
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            GraphAgentFactory({"worker": SubmitAgent(), "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "waiter-artifacts"),
            worktree_execution_lock=worktree_lock,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, FixedClock())
        item = await dispatcher.agent_dispatch_item(
            run_id=run_id,
            node_id=lease.node_id,
            lease_id=lease.lease_id,
            execution_id=lease.execution_id,
            generation=lease.generation,
        )
        assert item is not None and item.status == "completed"
        await executor.dispatch(item)
        await asyncio.wait_for(worktree_lock.waiting.wait(), timeout=5)
        executor.cancel_all()
        await asyncio.sleep(0.05)
        projection = await controller.read_projection(run_id)
        assert leases_view(projection)[lease.lease_id].state == "active"
        assert executor.is_running(lease.execution_id)
        assert not any(
            event.event_type == "agent_died" for event in await _events(session_factory, run_id)
        )

        worktree_lock.release()
        with pytest.raises(WorktreeSettlementError, match="cancelled waiter"):
            await executor.wait_for_all()
        assert worktree_lock.locked()
    finally:
        if worktree_lock.locked():
            worktree_lock.release()
        await engine.dispose()


async def _exercise_never_claimed_dispatch_quiescence(
    tmp_path: Path, *, pre_cancelled: bool
) -> None:
    engine = create_engine(tmp_path / "never-claimed-quiescence.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "never-claimed-repo"
    _init_repo(repo)
    run_id = "never-claimed-quiescence"
    dispatch_order: list[str] = []
    try:
        await _create_graph_run(session_factory, _graph_routine(), run_id=run_id, repo=repo)
        controller = await _seed_active_run(
            session_factory, run_id, FixedClock(), SequentialIds(), routine=_graph_routine()
        )
        scheduled = await controller.handle_command(
            run_id, await controller.current_position(run_id), "schedule_tick", {"max_grants": 1}
        )
        dispatch = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
        assert dispatch.status == "pending" and dispatch.attempts == 0
        driver = _build_driver(
            session_factory,
            repo=repo,
            agents={"worker": SubmitAgent(), "verifier": GradingAgent("A")},
            dispatch_order=dispatch_order,
        )
        if pre_cancelled:
            await controller.handle_command(
                run_id, await controller.current_position(run_id), "cancel"
            )

        await driver.quiesce_run(run_id, reason="operator cancellation", retry_after_recovery=False)

        projection = await controller.read_projection(run_id)
        assert leases_view(projection)[str(dispatch.payload["lease_id"])].state == "revoked"
        assert not execution_attempts_view(projection)
        assert (
            any(
                event.event_type == "agent_died" for event in await _events(session_factory, run_id)
            )
            is not pre_cancelled
        )
        assert dispatch_order == []
    finally:
        await engine.dispose()


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_quiescence_revokes_never_claimed_dispatch_without_starting_runner(
    tmp_path: Path,
) -> None:
    await _exercise_never_claimed_dispatch_quiescence(tmp_path, pre_cancelled=False)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_quiescence_accepts_already_cancelled_never_claimed_dispatch(
    tmp_path: Path,
) -> None:
    await _exercise_never_claimed_dispatch_quiescence(tmp_path, pre_cancelled=True)


@pytest.mark.asyncio
async def test_owned_but_stalled_staged_submission_is_quiesced_and_rearmed(
    tmp_path: Path,
) -> None:
    """A task object cannot hide durable staged-without-witness stagnation."""
    engine = create_engine(tmp_path / "graph-liveness-staged.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = tmp_path / "repo-staged"
    _init_repo(repo)
    run_id = "owned-stalled-stage"
    graph_clock = FixedClock()
    ids = SequentialIds()

    class InProcessStagedAgent(StagedThenSuccessfulAgent):
        @property
        def info(self) -> AgentRunnerInfo:
            return AgentRunnerInfo(
                agent_runner_type=AgentRunnerType.CODEX_SERVER,
                name="scripted-staged-runner",
                runtime_observation=RunnerRuntimeObservationCapability(
                    mode="non_process_owning", reason="scripted in-process runner"
                ),
            )

    stalled_agent = InProcessStagedAgent()
    held_driver_release = asyncio.Event()
    driver_starts: list[str] = []

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def held_driver(received_run_id: str) -> None:
        driver_starts.append(received_run_id)
        await held_driver_release.wait()

    try:
        await _create_graph_run(
            session_factory,
            _graph_routine(),
            run_id=run_id,
            repo=repo,
        )
        controller = await _seed_active_run(
            session_factory, run_id, graph_clock, ids, routine=_graph_routine()
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            GraphAgentFactory({"worker": stalled_agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-staged"),
            utcnow=graph_clock.now,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, graph_clock)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        await dispatcher.dispatch_pending()
        await stalled_agent.staged.wait()

        graph_clock.advance(600)
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=held_driver,
            graph_staged_submission_deadline=30,
            liveness_clock=graph_clock,
        )
        assert await consumer.arm_graph_run(run_id) is True
        await asyncio.sleep(0)
        assert consumer.graph_driver_ownership(run_id).owned is True

        reconciled = await consumer.reconcile_graph_liveness_once()

        assert reconciled.already_owned == 0
        assert reconciled.rearmed_run_ids == (run_id,)
        assert driver_starts == [run_id, run_id]
        assert consumer.graph_driver_ownership(run_id).generation == 2
        async with session_factory() as session:
            durable = await GraphRuntimeSupervisionRepository(session).get(run_id)
            canonical_actions = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "graph_runtime_reconciled",
                    )
                )
            )
        assert durable is not None
        assert durable.last_action == "stalled_submission_rearmed"
        assert durable.staged_count == 1
        assert durable.witnessed_count == 0
        assert durable.stalled_execution_id is not None
        assert durable.no_progress_attempts == 1
        assert len(canonical_actions) == 1
    finally:
        held_driver_release.set()
        if "consumer" in locals():
            await consumer._quiesce_graph_run(run_id)
        stalled_agent.finish.set()
        if "executor" in locals():
            await executor.wait_for_all()
        await engine.dispose()


class _LateInProcessWriter(StagedThenSuccessfulAgent):
    """A sent close does not imply the old in-process owner has exited."""

    def __init__(self) -> None:
        super().__init__()
        self.cancellation_started = asyncio.Event()
        self.allow_final_write = asyncio.Event()
        self.final_write_done = asyncio.Event()

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="late-in-process-writer",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning", reason="scripted in-process runner"
            ),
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
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self._bind_execution(context)
        marker = Path(context.working_dir, "late-owner-write.txt")
        await on_submit()
        self.staged.set()
        try:
            await self.finish.wait()
        except asyncio.CancelledError:
            self.cancellation_started.set()
            await self.allow_final_write.wait()
            marker.write_text("old owner final write\n", encoding="utf-8")
            self.final_write_done.set()
            raise
        return ExecutionResult(success=True)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_unavailable_liveness_view_remains_failed_and_other_runs_are_observed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = create_engine(tmp_path / "unavailable-liveness.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    invoked: list[str] = []
    release = asyncio.Event()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    async def held_graph_runner(run_id: str) -> None:
        invoked.append(run_id)
        await release.wait()

    try:
        await _save_active_run(session_factory, "a-unavailable")
        await _save_active_run(session_factory, "b-healthy")
        async with session_factory() as session:
            checkpoint = await session.get(GraphProjectionCheckpointModel, "a-unavailable")
            assert checkpoint is not None
            await session.delete(checkpoint)
            await session.commit()
        consumer = SignalConsumer(
            session_factory,
            create_service,
            graph_runner=held_graph_runner,
        )
        for _ in range(2):
            result = await consumer.reconcile_graph_liveness_once()
            assert result.failed_run_ids == ("a-unavailable",)
            assert result.graph_runs == 2
        await asyncio.sleep(0)
        assert invoked == ["b-healthy"]
        assert not consumer.graph_driver_ownership("a-unavailable").owned
        async with session_factory() as session:
            view = await read_graph_lifecycle_view(session, "a-unavailable")
            assert view.run_state == "active"
            assert await GraphRuntimeSupervisionRepository(session).get("a-unavailable") is None
        warnings = [
            record for record in caplog.records if "observation unavailable" in record.message
        ]
        assert len(warnings) == 2
        assert all(record.exc_info is None for record in warnings)
        assert all("a-unavailable" in record.message for record in warnings)
        assert all("read_model=graph_projection_snapshot" in record.message for record in warnings)
        assert all("reason=missing_or_stale" in record.message for record in warnings)
        assert all("current_position=" in record.message for record in warnings)
    finally:
        release.set()
        await asyncio.sleep(0)
        await engine.dispose()
