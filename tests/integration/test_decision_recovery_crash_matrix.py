"""Decision-v1 crash boundaries through production recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType
from sqlalchemy import delete, select, text as sql_text

from orchestrator.db import (
    EventV2Model,
    GraphOutboxModel,
    GraphProjectionCheckpointModel,
    SqliteEventStore,
    commit_with_event_outbox,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    execution_attempts_view,
    leases_view,
    node_states_view,
    output_record_payloads_view,
    StoredArtifactRef,
)
from orchestrator.graph_runtime import (
    CrashBarrierPoint,
    DisabledCrashBarrier,
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    recover,
    reconcile_runtime,
    replay_decision_answer_receipt,
    resolve_orchestrator_source_root,
    StaticGraphAgentFactory,
    StaleProjectionError,
)
from orchestrator.graph_runtime.process_ownership import read_runner_process_identity
from orchestrator.runners import (
    seed_default_agents,
    AgentExecutionError,
    AgentRunnerInfo,
    ExecutionResult,
    RunnerRuntimeObservationCapability,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    SubmissionAcknowledgement,
    SubmissionInvocation,
    SubmissionRejectedError,
)
from tests.integration.test_graph_decision_runtime import (
    _DecisionRunner,
    _init_repo,
)
from orchestrator.workflow import GraphRunnerRuntimeObserved, SignalEnqueued
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.test_graph_decisions import decision_successor_events


class _ProcessCrash(BaseException):
    """Stand-in for the child disappearing at an exact durable boundary."""


class _CrashAfterCloseDeliveryRunner(_DecisionRunner):
    """Persist a real stage and stop delivery, then die before terminal observation."""

    async def execute(
        self, context: Any, _on_checklist_update: Any, on_submit: Any, **_kwargs: Any
    ):
        invocation = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="close-crash-answer",
            transport_channel="scripted-crash-transport",
            transport_session_id="close-crash-session",
            transport_request_id="close-crash-delivery",
            arguments={
                "outputs": {
                    "decision": {
                        "disposition": "proceed",
                        "implementation_notes": "Persist before the scripted crash.",
                    }
                }
            },
        )
        await on_submit(invocation)
        assert self._close_request_id is not None
        assert self.terminal_close_calls == 1
        raise _ProcessCrash("after successful close delivery, before terminal observation")


class _CrashDuringCloseDeliveryRunner(_DecisionRunner):
    """Lose the stop acknowledgement after durable delivery-started evidence."""

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self._close_request_id = request.close_request_id
        self.terminal_close_calls += 1
        raise _ProcessCrash("close transport result was lost")


class _ReturnedWithLiveChildRunner(_DecisionRunner):
    """A provider wrapper returns while its exact child can still write."""

    def __init__(self, *args: Any, marker: Path, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.marker = marker
        self.child: asyncio.subprocess.Process | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CODEX_SERVER,
            name="returning-live-child",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process", reason="disposable exact child process"
            ),
        )

    async def execute(
        self,
        _context: Any,
        _on_checklist_update: Any,
        _on_submit: Any,
        *,
        on_agent_metadata: Any = None,
        **_kwargs: Any,
    ) -> ExecutionResult:
        self.child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            (
                "import pathlib, sys, time; p = pathlib.Path(sys.argv[1]); "
                "\nwhile True:\n"
                " p.open('a', encoding='utf-8').write('write\\n')\n"
                " time.sleep(0.01)\n"
            ),
            str(self.marker),
        )
        async with asyncio.timeout(5):
            while not self.marker.exists() or self.marker.stat().st_size == 0:
                await asyncio.sleep(0.01)
        assert on_agent_metadata is not None
        await on_agent_metadata({"pid": self.child.pid})
        return ExecutionResult(success=False)


class _WaitForCancellationDecisionRunner(_DecisionRunner):
    """Do not report completion until the racing cancellation has committed."""

    def __init__(self, *args: Any, cancellation_committed: asyncio.Event, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cancellation_committed = cancellation_committed

    async def execute(self, *args: Any, **kwargs: Any) -> ExecutionResult:
        result = await super().execute(*args, **kwargs)
        await self._cancellation_committed.wait()
        return result


class _CrashAtBoundary:
    def __init__(self, point: CrashBarrierPoint) -> None:
        self.point = point
        self.reached = asyncio.Event()

    async def wait_if_armed(
        self,
        *,
        run_id: str,
        execution_id: str,
        point: CrashBarrierPoint,
        observation: Any = None,
    ) -> None:
        del run_id, execution_id, observation
        if point == self.point:
            self.reached.set()
            raise _ProcessCrash(point)

    def read_status(self) -> None:
        return None


class _EnvironmentRejectedDecisionRunner(_DecisionRunner):
    """Represent an adapter propagating a non-correctable callback rejection."""

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise SubmissionRejectedError(
            SubmissionAcknowledgement(
                disposition="rejected",
                message="validation environment is unavailable",
                rejection_category="validation_environment_blocked",
            )
        )


class _ProcessFailedDecisionRunner(_DecisionRunner):
    """Represent a provider-neutral runner process failure."""

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AgentExecutionError("codex_server", "provider process exited")


class _RejectionBudgetDecisionRunner(_DecisionRunner):
    """Exercise trusted ingress identities without provider-specific retry state."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.acknowledgements: list[SubmissionAcknowledgement] = []
        self.authored_delivery_count = 0
        self.rejection_stop_calls = 0

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=30,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="unused-test-close-session",
            disposition="stop_sent",
        )

    async def request_submission_rejection_stop(self) -> None:
        self.rejection_stop_calls += 1

    async def execute(
        self,
        _context: Any,
        _on_checklist_update: Any,
        on_submit: Any,
        **_kwargs: Any,
    ) -> ExecutionResult:
        invalid_arguments = {"outputs": {"decision": {"disposition": "not-a-batch-decision"}}}
        first = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="answer-1",
            transport_channel="trusted-test-ingress",
            transport_session_id="session-before-restart",
            transport_request_id="delivery-1",
            arguments=invalid_arguments,
        )
        self.authored_delivery_count += 1
        for invocation in (first, first):
            try:
                await on_submit(invocation)
            except SubmissionRejectedError as exc:
                self.acknowledgements.append(exc.acknowledgement)

        fresh = GraphController(
            self._sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        after_redelivery = execution_attempts_view(await fresh.read_projection(_context.run_id))[
            self._execution_id
        ]
        assert len(after_redelivery.decision_answer_rejections) == 1

        second = first.model_copy(
            update={
                "answer_attempt_id": "answer-2",
                "transport_session_id": "session-after-restart",
                "transport_request_id": "delivery-2",
            }
        )
        self.authored_delivery_count += 1
        try:
            await on_submit(second)
        except SubmissionRejectedError as exc:
            self.acknowledgements.append(exc.acknowledgement)

        after_second = execution_attempts_view(await fresh.read_projection(_context.run_id))[
            self._execution_id
        ]
        assert len(after_second.decision_answer_rejections) == 2
        return ExecutionResult(success=True)


class _PausedInvalidDecisionRunner(_DecisionRunner):
    """Send an invalid answer through the managed callback after pause."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.acknowledgement: SubmissionAcknowledgement | None = None
        self.authority_error: str | None = None

    async def execute(
        self, context: Any, _on_checklist_update: Any, on_submit: Any, **_kwargs: Any
    ) -> ExecutionResult:
        position = await self._controller.current_position(context.run_id)
        pausing = await self._controller.handle_command(context.run_id, position, "pause")
        await self._controller.handle_command(context.run_id, pausing.projection_position, "pause")
        invocation = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="paused-answer",
            transport_channel="trusted-test-ingress",
            transport_session_id="paused-session",
            transport_request_id="paused-delivery",
            arguments={"outputs": {"decision": {"disposition": "invalid-decision"}}},
        )
        try:
            await on_submit(invocation)
        except SubmissionRejectedError as exc:
            self.acknowledgement = exc.acknowledgement
        except ValueError as exc:
            self.authority_error = str(exc)
        else:
            raise AssertionError("paused invalid answer must be rejected")
        assert not execution_attempts_view(await self._controller.read_projection(context.run_id))[
            self._execution_id
        ].decision_answer_rejections
        return ExecutionResult(success=False)


class _ConflictingDeliveryDecisionRunner(_DecisionRunner):
    """Reuse one trusted delivery identity with different authored content."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.acknowledgements: list[SubmissionAcknowledgement] = []
        self.rejection_stop_calls = 0

    async def request_submission_rejection_stop(self) -> None:
        self.rejection_stop_calls += 1

    async def execute(
        self,
        _context: Any,
        _on_checklist_update: Any,
        on_submit: Any,
        **_kwargs: Any,
    ) -> ExecutionResult:
        first = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="answer-1",
            transport_channel="trusted-test-ingress",
            transport_session_id="session-before-restart",
            transport_request_id="delivery-1",
            arguments={"outputs": {"decision": {"disposition": "invalid-first"}}},
        )
        conflicting = first.model_copy(
            update={"arguments": {"outputs": {"decision": {"disposition": "invalid-conflict"}}}}
        )
        for invocation in (first, conflicting):
            try:
                await on_submit(invocation)
            except SubmissionRejectedError as exc:
                self.acknowledgements.append(exc.acknowledgement)
        return ExecutionResult(success=True)


class _ConcurrentRejectionCommandRunner(_DecisionRunner):
    """Race distinct durable rejection commands at the canonical writer."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.accepted_delivery_count = 0
        self.rejected_delivery_count = 0

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=30,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="unused-test-close-session",
            disposition="stop_sent",
        )

    async def execute(
        self,
        context: Any,
        _on_checklist_update: Any,
        _on_submit: Any,
        **_kwargs: Any,
    ) -> ExecutionResult:
        attempt = execution_attempts_view(await self._controller.read_projection(context.run_id))[
            self._execution_id
        ]
        gate = asyncio.Barrier(3)

        async def record_distinct_rejection(index: int) -> bool:
            await gate.wait()
            payload = {
                "execution_id": self._execution_id,
                "node_id": attempt.node_id,
                "lease_id": attempt.lease_id,
                "lease_generation": attempt.lease_generation,
                "answer_attempt_id": f"race-attempt-{index}",
                "delivery_id": hashlib.sha256(f"race-delivery-{index}".encode()).hexdigest(),
                "transport_channel": "concurrent-test-ingress",
                "transport_session_id": "race-session",
                "transport_request_id": f"race-request-{index}",
                "answer_sha256": hashlib.sha256(f"payload-{index}".encode()).hexdigest(),
                "failure_diagnostic": {
                    "schema_version": 1,
                    "category": "answer_validation",
                    "code": "answer.invalid",
                    "message": "invalid answer from concurrent caller",
                    "next_action": "correct_answer",
                    "correction_allowed": True,
                    "protected_evidence_refs": [],
                },
            }
            for _ in range(5):
                position = await self._controller.current_position(context.run_id)
                try:
                    result = await self._controller.handle_command(
                        context.run_id,
                        position,
                        "record_decision_answer_rejection",
                        payload,
                    )
                    return any(
                        event.event_type == "decision_answer_rejected" for event in result.events
                    )
                except StaleProjectionError:
                    continue
            raise AssertionError("concurrent rejection command exhausted stale retries")

        outcomes = await asyncio.gather(*(record_distinct_rejection(index) for index in range(3)))
        self.accepted_delivery_count = sum(outcomes)
        self.rejected_delivery_count = len(outcomes) - self.accepted_delivery_count
        return ExecutionResult(success=True)


class _ManagedStageRejectionRaceRunner(_DecisionRunner):
    """Race managed staging against the final durable rejection allowance."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stage_rejected = False

    async def execute(
        self,
        context: Any,
        _on_checklist_update: Any,
        on_submit: Any,
        **_kwargs: Any,
    ) -> ExecutionResult:
        attempt = execution_attempts_view(await self._controller.read_projection(context.run_id))[
            self._execution_id
        ]
        first = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="race-first-answer",
            transport_channel="managed-race-ingress",
            transport_session_id="race-session",
            transport_request_id="race-first-delivery",
            arguments={"outputs": {"decision": {"disposition": "invalid-answer"}}},
        )
        try:
            await on_submit(first)
        except SubmissionRejectedError:
            pass

        second_payload = {
            "execution_id": self._execution_id,
            "node_id": attempt.node_id,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "answer_attempt_id": "race-second-answer",
            "delivery_id": hashlib.sha256(b"race-second-delivery").hexdigest(),
            "transport_channel": "managed-race-ingress",
            "transport_session_id": "race-session",
            "transport_request_id": "race-second-delivery",
            "answer_sha256": hashlib.sha256(b"race-second-invalid-payload").hexdigest(),
            "failure_diagnostic": {
                "schema_version": 1,
                "category": "answer_validation",
                "code": "answer.invalid",
                "message": "Invalid answer",
                "next_action": "correct_answer",
                "correction_allowed": True,
                "protected_evidence_refs": [],
            },
        }

        async def record_second_rejection() -> None:
            position = await self._controller.current_position(context.run_id)
            await self._controller.handle_command(
                context.run_id,
                position,
                "record_decision_answer_rejection",
                second_payload,
            )

        valid = SubmissionInvocation(
            execution_id=self._execution_id,
            answer_attempt_id="race-valid-answer",
            transport_channel="managed-race-ingress",
            transport_session_id="race-session",
            transport_request_id="race-valid-delivery",
            arguments={
                "outputs": {
                    "decision": {
                        "disposition": "proceed",
                        "implementation_notes": "Proceed with the selected batch.",
                    }
                }
            },
        )
        gate = asyncio.Event()

        async def submit_valid() -> None:
            await gate.wait()
            try:
                await on_submit(valid)
            except (SubmissionRejectedError, ValueError):
                self.stage_rejected = True

        async def reject_second() -> None:
            await gate.wait()
            await record_second_rejection()

        async def release() -> None:
            gate.set()

        await asyncio.gather(submit_valid(), reject_second(), release())
        return ExecutionResult(success=True)


def _decision_seed(run_id: str) -> list[Any]:
    """Use the same generated successor graph as the production decision test."""
    source_events = decision_successor_events()
    planner_authority = next(
        event.payload
        for event in source_events
        if event.event_type == "node_created" and event.payload.get("node_id") == "planner-plan"
    )
    cache_authority_hash = next(
        event.payload["cache_authority_hash"]
        for event in source_events
        if event.event_type == "node_created" and event.payload.get("node_id") == "root"
    )
    output: list[Any] = []
    for event in source_events:
        payload = dict(event.payload)
        if event.event_type == "node_created":
            payload.setdefault("cache_authority_hash", cache_authority_hash)
        if event.event_type == "node_created" and payload.get("node_id") == "root":
            for key in (
                "reliable_plan_skeleton_id",
                "reliable_plan_assignment_carrier",
                "reliable_plan_qualification_evidence_hash",
            ):
                payload[key] = planner_authority[key]
            payload.update(
                {
                    "reliable_plan_selected_runner_type": "codex_server",
                    "reliable_plan_assignment_role": "planner",
                    "runner_model_override": "test-model",
                    "profile": "architect",
                }
            )
        if event.event_type == "node_created" and payload.get("node_id") == "planner-plan":
            payload.update(
                {
                    "state": "planned",
                    "reliable_plan_assignment_role": "successor_planner",
                    "reliable_plan_selected_runner_type": "codex_server",
                    "runner_model_override": "test-model",
                    "profile": "architect",
                }
            )
        if event.event_type == "edge_created":
            selector = payload.get("accepted_record_selector")
            if isinstance(selector, dict) and "record_type" not in selector:
                record_type = {
                    "semantic_artifact": "semantic_artifact",
                    "verification_report": "verification_report",
                }.get(str(payload.get("to_port")), "requirement_record")
                payload["accepted_record_selector"] = {
                    **selector,
                    "record_type": record_type,
                }
        output.append(event.model_copy(update={"run_id": run_id, "payload": payload}))

    requirement_events = [
        event
        for event in output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "requirement_record"
    ]
    output = [event for event in output if event not in requirement_events]
    plan_index = next(
        index
        for index, event in enumerate(output)
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_id") == "accepted-decision-plan"
    )
    output[plan_index:plan_index] = requirement_events
    positioned: list[Any] = []
    for position, event in enumerate(output, start=1):
        payload = dict(event.payload)
        if event.event_type == "output_record_accepted":
            payload["graph_position"] = position
        positioned.append(event.model_copy(update={"position": position, "payload": payload}))
    final: list[Any] = []
    for event in positioned:
        payload = dict(event.payload)
        if event.event_type == "input_bound":
            record_ids = cast(list[str], payload["record_ids"])
            payload["bound_at_position"] = event.position
            payload["record_bound_positions"] = {
                record_id: event.position for record_id in record_ids
            }
        final.append(event.model_copy(update={"payload": payload}))
    return final


async def _exercise_decision_v1_crash_matrix(
    tmp_path: Path,
    point: str,
    *,
    lose_projection_checkpoint: bool = False,
    crash_after_close_delivery: bool = False,
    crash_during_close_delivery: bool = False,
    surviving_child: bool = False,
    uninspectable_observation: bool = False,
    old_outbox_schema: bool = False,
) -> None:
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "decision-crash.db")
    await init_db(engine)
    if old_outbox_schema:
        async with engine.begin() as connection:
            await connection.execute(
                sql_text("CREATE UNIQUE INDEX uq_graph_outbox_event_id ON graph_outbox(event_id)")
            )
        # Startup creates missing tables but cannot rewrite a preexisting index.
        await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    clock = FakeClock()
    controller = GraphController(sessions, clock, SequentialIdGenerator(), auto_dispatch=False)
    run_id = f"decision-crash-{point}"
    child: asyncio.subprocess.Process | None = None
    writer_marker = worktree / "orphan-writes.txt"
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "decision-crash-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner_type = (
            _CrashDuringCloseDeliveryRunner
            if crash_during_close_delivery
            else _CrashAfterCloseDeliveryRunner
            if crash_after_close_delivery
            else _DecisionRunner
        )
        runner = runner_type(controller, sessions, artifacts, lease.execution_id)
        barrier = (
            DisabledCrashBarrier()
            if crash_after_close_delivery or crash_during_close_delivery
            else _CrashAtBoundary(point)
        )

        def build_runner(
            _runner_type: AgentRunnerType,
            _runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ) -> _DecisionRunner:
            del run_id, phase
            return runner

        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, runner_builder=build_runner),
            worktree_path=worktree,
            artifact_store=artifacts,
            crash_barrier=barrier,
            utcnow=clock.now,
        )
        await executor.dispatch(dispatch_item)
        expected_crash = (
            "close transport result was lost"
            if crash_during_close_delivery
            else "after successful close delivery, before terminal observation"
            if crash_after_close_delivery
            else point
        )
        # The executor reports its owned task failure; a simulated process loss
        # must actually reach the requested boundary before we test recovery.
        with pytest.raises(_ProcessCrash, match=expected_crash):
            await executor.wait_for_all(timeout_seconds=10)
        if point in {"after_witness_pre_finalization", "after_commit_pre_ack"}:
            async with sessions() as session:
                events_at_failure = await GraphEventStore(session).read_run(run_id)
                outbox_at_failure = await session.scalars(
                    select(GraphOutboxModel).where(GraphOutboxModel.run_id == run_id)
                )
                outbox_diagnostics = [
                    (row.kind, row.status, row.attempts, row.last_error)
                    for row in outbox_at_failure
                ]
            assert runner.duplicate_acknowledgement is not None, (
                "submission did not return to the scripted runner",
                runner.submission_rejected,
                runner.conflict_rejected,
                [
                    (
                        event.event_type,
                        event.payload.get("reason"),
                        event.payload.get("error_detail"),
                        event.payload.get("command_type"),
                    )
                    for event in events_at_failure[-8:]
                ],
                outbox_diagnostics,
            )
            assert runner.terminal_close_calls == 1, (
                "scripted completion requires one observed durable close request",
                runner.terminal_close_calls,
                runner.duplicate_acknowledgement,
            )
        if not crash_after_close_delivery and not crash_during_close_delivery:
            assert barrier.reached.is_set()
            if point == "after_staging_pre_witness":
                async with sessions() as session:
                    stage_effects = list(
                        await session.scalars(
                            select(GraphOutboxModel)
                            .where(GraphOutboxModel.run_id == run_id)
                            .where(GraphOutboxModel.kind.in_(["runner_close", "snapshot_publish"]))
                            .order_by(GraphOutboxModel.outbox_id)
                        )
                    )
                assert [row.kind for row in stage_effects[:2]] == [
                    "runner_close",
                    "snapshot_publish",
                ]
                assert stage_effects[0].event_id != stage_effects[1].event_id
                async with sessions() as session:
                    accepted_events = await GraphEventStore(session).read_run(run_id)
                assert all(
                    any(event.event_id == row.event_id for event in accepted_events)
                    for row in stage_effects[:2]
                )
                assert stage_effects[0].payload["event_id"] == stage_effects[0].event_id
                assert stage_effects[0].payload["close_request_id"] == (
                    execution_attempts_view(await controller.read_projection(run_id))[
                        lease.execution_id
                    ].close_request_id
                )
        else:
            staged_attempt = execution_attempts_view(await controller.read_projection(run_id))[
                lease.execution_id
            ]
            assert staged_attempt.state == "submission_staged"
            assert staged_attempt.close_request_id == runner._close_request_id
            async with sessions() as session:
                pre_restart_events = await GraphEventStore(session).read_run(run_id)
            assert (
                sum(
                    event.event_type == "runner_submission_staged"
                    and event.payload.get("execution_id") == lease.execution_id
                    for event in pre_restart_events
                )
                == 1
            )
            assert not any(
                event.event_type
                in {
                    "runner_completion_witnessed",
                    "runner_execution_finalized",
                }
                and event.payload.get("execution_id") == lease.execution_id
                for event in pre_restart_events
            )
            async with sessions() as session:
                close_delivery_rows = list(
                    await session.scalars(
                        select(EventV2Model)
                        .where(EventV2Model.aggregate_id == run_id)
                        .where(EventV2Model.event_type == "graph_runner_close_delivery_observed")
                        .order_by(EventV2Model.position)
                    )
                )
            assert [json.loads(row.payload)["state"] for row in close_delivery_rows] == (
                ["delivery_started"]
                if crash_during_close_delivery
                else ["delivery_started", "stop_sent"]
            )

        if surviving_child or uninspectable_observation:
            identity = None
            if surviving_child:
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    (
                        "import pathlib, sys, time; p = pathlib.Path(sys.argv[1]); "
                        "\nwhile True:\n"
                        " p.open('a', encoding='utf-8').write('write\\n')\n"
                        " time.sleep(0.01)\n"
                    ),
                    str(writer_marker),
                )
                async with asyncio.timeout(5):
                    while not writer_marker.exists() or writer_marker.stat().st_size == 0:
                        await asyncio.sleep(0.01)
                identity = read_runner_process_identity(child.pid)
                assert identity is not None
            async with sessions() as session:
                await create_wired_event_store_v2(session).append(
                    GraphRunnerRuntimeObserved(
                        run_id=run_id,
                        node_id="planner-plan",
                        execution_id=lease.execution_id,
                        lease_id=lease.lease_id,
                        lease_generation=lease.generation,
                        runner_type="disposable_child",
                        state=(
                            "exact_identity_available" if identity is not None else "unreported"
                        ),
                        pid=identity.pid if identity is not None else None,
                        process_create_time=(
                            identity.create_time if identity is not None else None
                        ),
                        command_sha256=(identity.command_sha256 if identity is not None else None),
                        reason=(
                            "orphaned writer still mutates the run worktree"
                            if identity is not None
                            else "host process identity could not be inspected"
                        ),
                        root_error=(
                            None if identity is not None else "host process identity unavailable"
                        ),
                    )
                )
                await commit_with_event_outbox(session)

        final_projection = projection
        events: list[Any] = []
        stable_counts: dict[str, int] | None = None
        for _restart_index in range(3):
            if lose_projection_checkpoint and _restart_index == 0:
                # A disposable test database may lose its cache. The event log
                # remains the only authority used to reconstruct this attempt.
                async with sessions() as session:
                    await session.execute(
                        delete(GraphProjectionCheckpointModel).where(
                            GraphProjectionCheckpointModel.run_id == run_id
                        )
                    )
                    await session.commit()
            restarted_controller = GraphController(
                sessions, clock, SequentialIdGenerator(), auto_dispatch=False
            )
            restarted_executor = GraphDispatchExecutor(
                sessions,
                restarted_controller,
                StaticGraphAgentFactory(
                    AgentRunnerType.CODEX_SERVER,
                    runner_builder=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                        AssertionError("decision recovery must not redispatch the model")
                    ),
                ),
                worktree_path=worktree,
                artifact_store=artifacts,
                utcnow=clock.now,
            )
            outbox = OutboxDispatcher(sessions, restarted_executor, clock)
            report = await recover(sessions, outbox, run_id=run_id)
            await reconcile_runtime(restarted_controller, restarted_executor, report, outbox)
            if surviving_child:
                assert child is not None
                await asyncio.wait_for(child.wait(), timeout=5)
                assert child.returncode is not None
                assert not writer_marker.exists()
                await asyncio.sleep(0.05)
                assert not writer_marker.exists()
            final_projection = await restarted_controller.read_projection(run_id)
            async with sessions() as session:
                events = await GraphEventStore(session).read_run(run_id)
            current_counts = {
                event_type: sum(event.event_type == event_type for event in events)
                for event_type in (
                    "runner_submission_staged",
                    "runner_completion_witnessed",
                    "runner_execution_finalized",
                    "decision_answer_rejected",
                )
            }
            if stable_counts is not None:
                assert current_counts == stable_counts
            stable_counts = current_counts
            attempts = execution_attempts_view(final_projection)
            assert tuple(attempts) == (lease.execution_id,)
            assert not attempts[lease.execution_id].decision_answer_rejections
            recovered_lease = leases_view(final_projection)[lease.lease_id]
            assert recovered_lease.execution_id == lease.execution_id
            assert recovered_lease.generation == lease.generation
            assert recovered_lease.state != "active"

        attempt = execution_attempts_view(final_projection)[lease.execution_id]
        counts = {
            "runner_submission_staged": sum(
                event.event_type == "runner_submission_staged" for event in events
            ),
            "runner_completion_witnessed": sum(
                event.event_type == "runner_completion_witnessed" for event in events
            ),
            "runner_execution_finalized": sum(
                event.event_type == "runner_execution_finalized" for event in events
            ),
            "decision_answer": sum(
                event.event_type == "output_record_accepted"
                and event.payload.get("record_type") == "decision_answer"
                for event in events
            ),
            "decision_patch": sum(
                event.event_type == "graph_patch_accepted"
                and event.payload.get("proposed_by_node_id") == "planner-plan"
                for event in events
            ),
        }
        if point == "pre_stage":
            assert attempt.state == "recovered"
            assert counts["runner_submission_staged"] == 0
            assert counts["runner_completion_witnessed"] == 0
            assert counts["runner_execution_finalized"] == 0
            assert counts["decision_answer"] == 0
            assert counts["decision_patch"] == 0
            assert node_states_view(final_projection)["planner-plan"] == "failed"
        elif point == "after_staging_pre_witness":
            assert attempt.state == "recovered"
            assert counts["runner_submission_staged"] == 1
            assert counts["runner_completion_witnessed"] == 0
            assert counts["runner_execution_finalized"] == 0
            assert counts["decision_answer"] == 0
            assert counts["decision_patch"] == 0
            assert node_states_view(final_projection)["planner-plan"] == "failed"
        else:
            assert attempt.state == "finalized"
            assert counts["runner_submission_staged"] == 1
            assert counts["runner_completion_witnessed"] == 1
            assert counts["runner_execution_finalized"] == 1
            assert counts["decision_answer"] == 1
            assert counts["decision_patch"] == 1
            assert node_states_view(final_projection)["planner-plan"] == "completed"
        assert len(
            [
                record
                for record in output_record_payloads_view(final_projection).values()
                if record.record_type == "decision_answer"
            ]
        ) == (1 if point in {"after_witness_pre_finalization", "after_commit_pre_ack"} else 0)
        if lose_projection_checkpoint:
            staged = next(
                event
                for event in events
                if event.event_type == "runner_submission_staged"
                and event.payload.get("execution_id") == lease.execution_id
            )
            assert staged.payload.get("close_request_id") is not None
            assert attempt.close_request_id == staged.payload["close_request_id"]
            assert staged.payload.get("decision_answer_receipt_ref") is not None
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()
        await engine.dispose()


async def _exercise_cancellation_commit_race(tmp_path: Path, *, race_command: str) -> None:
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "cancellation-commit-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    clock = FakeClock()
    run_id = f"cancel-races-{race_command}"
    cancellation_started = asyncio.Event()
    cancellation_committed = asyncio.Event()
    committed_commands: list[str] = []
    commands_committed_before_cancel: tuple[str, ...] | None = None
    finalized_visible_to_cancel_writer = False
    signal_task: asyncio.Task[None] | None = None

    async def enqueue_cancel() -> None:
        nonlocal commands_committed_before_cancel, finalized_visible_to_cancel_writer
        cancellation_started.set()
        async with sessions() as session:
            await SqliteEventStore(session).append(
                [
                    SignalEnqueued(
                        run_id=run_id,
                        signal_type="cancel",
                        payload={"source": "controlled-commit-race"},
                    )
                ]
            )
            finalized_visible_to_cancel_writer = any(
                event.event_type == "runner_execution_finalized"
                and event.payload.get("execution_id") == lease.execution_id
                for event in await GraphEventStore(session).read_run(run_id)
            )
            await session.commit()
        commands_committed_before_cancel = tuple(committed_commands)
        cancellation_committed.set()

    async def observe_commit(
        phase: str,
        observed_run_id: str,
        command_type: str,
        _events: tuple[Any, ...],
    ) -> None:
        nonlocal signal_task
        if phase == "after_commit" and observed_run_id == run_id:
            committed_commands.append(command_type)
            if command_type == race_command and signal_task is not None:
                await signal_task
        if (
            phase == "before_commit"
            and observed_run_id == run_id
            and command_type == race_command
            and signal_task is None
        ):
            signal_task = asyncio.create_task(enqueue_cancel())
            await cancellation_started.wait()
            # Give the other connection a turn to contend for SQLite's writer
            # lock while this canonical command is still inside its transaction.
            await asyncio.sleep(0)

    controller = GraphController(
        sessions,
        clock,
        SequentialIdGenerator(),
        auto_dispatch=False,
        command_commit_observer=observe_commit,
    )
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "cancel-race-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        lease = next(
            lease
            for lease in leases_view(await controller.read_projection(run_id)).values()
            if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "cancel-race-artifacts")
        if race_command == "stage_runner_submission":
            runner: _DecisionRunner = _WaitForCancellationDecisionRunner(
                controller,
                sessions,
                artifacts,
                lease.execution_id,
                cancellation_committed=cancellation_committed,
            )
        else:
            runner = _DecisionRunner(controller, sessions, artifacts, lease.execution_id)

        def build_runner(
            _runner_type: AgentRunnerType,
            _runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ) -> _DecisionRunner:
            del run_id, phase
            return runner

        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, runner_builder=build_runner),
            worktree_path=worktree,
            artifact_store=artifacts,
            utcnow=clock.now,
        )
        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)
        assert signal_task is not None
        await signal_task

        attempt = execution_attempts_view(await controller.read_projection(run_id))[
            lease.execution_id
        ]
        async with sessions() as session:
            graph_events = await GraphEventStore(session).read_run(run_id)
            cancel_rows = list(
                await session.scalars(
                    select(EventV2Model).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "signal_enqueued",
                    )
                )
            )
        next(
            event
            for event in graph_events
            if event.event_type == "runner_submission_staged"
            and event.payload.get("execution_id") == lease.execution_id
        )
        assert len(cancel_rows) == 1
        next(
            event
            for event in graph_events
            if event.event_type == "runner_completion_witnessed"
            and event.payload.get("execution_id") == lease.execution_id
        )
        next(
            event
            for event in graph_events
            if event.event_type == "runner_execution_finalized"
            and event.payload.get("execution_id") == lease.execution_id
        )
        assert attempt.state == "finalized"
        assert attempt.close_request_id == runner._close_request_id
        assert runner.terminal_close_calls == 1
        assert commands_committed_before_cancel is not None
        if race_command == "stage_runner_submission":
            assert "stage_runner_submission" in commands_committed_before_cancel
            assert "witness_runner_completion" not in commands_committed_before_cancel
            assert "finalize_runner_execution" not in commands_committed_before_cancel
            assert (
                committed_commands.index("stage_runner_submission")
                < committed_commands.index("witness_runner_completion")
                < committed_commands.index("finalize_runner_execution")
            )
        else:
            # The SQL writer sees the finalized event even if the controller's
            # post-commit observer runs after this other connection commits.
            assert finalized_visible_to_cancel_writer
    finally:
        if signal_task is not None and not signal_task.done():
            signal_task.cancel()
            await asyncio.gather(signal_task, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_decision_v1_replays_after_commit_without_duplicate_effects(tmp_path: Path) -> None:
    """A committed finalization survives loss of the caller acknowledgement."""
    await _exercise_decision_v1_crash_matrix(tmp_path, "after_commit_pre_ack")


@pytest.mark.asyncio
async def test_decision_v1_crash_before_stage_commit_recovers_after_restart(
    tmp_path: Path,
) -> None:
    await _exercise_decision_v1_crash_matrix(tmp_path, "pre_stage")


@pytest.mark.asyncio
async def test_decision_v1_crash_after_stage_commit_preserves_receipt_without_witness(
    tmp_path: Path,
) -> None:
    await _exercise_decision_v1_crash_matrix(tmp_path, "after_staging_pre_witness")


@pytest.mark.asyncio
async def test_staged_close_effect_commits_on_existing_unique_event_id_schema(
    tmp_path: Path,
) -> None:
    await _exercise_decision_v1_crash_matrix(
        tmp_path, "after_staging_pre_witness", old_outbox_schema=True
    )


@pytest.mark.asyncio
async def test_paused_invalid_answer_via_managed_callback_spends_no_allowance(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "paused-invalid-answer.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "paused-invalid-answer"
    try:
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": _decision_seed(run_id)}
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "paused-answer-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner = _PausedInvalidDecisionRunner(controller, sessions, artifacts, lease.execution_id)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )
        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)
        assert runner.authority_error is not None
        assert "graph run is not active" in runner.authority_error
        assert not execution_attempts_view(await controller.read_projection(run_id))[
            lease.execution_id
        ].decision_answer_rejections
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        assert not any(event.event_type == "decision_answer_rejected" for event in events)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_returned_live_child_does_not_finalize_before_owned_exit(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "returned-live-child.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    clock = FakeClock()
    controller = GraphController(sessions, clock, SequentialIdGenerator(), auto_dispatch=False)
    run_id = "returned-live-child"
    marker = worktree / "live-child-writes.txt"
    runner: _ReturnedWithLiveChildRunner | None = None
    try:
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": _decision_seed(run_id)}
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "live-child-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner = _ReturnedWithLiveChildRunner(
            controller, sessions, artifacts, lease.execution_id, marker=marker
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
            utcnow=clock.now,
        )
        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)
        assert runner.child is not None
        await asyncio.wait_for(runner.child.wait(), 5)
        assert runner.child.returncode is not None
        assert not marker.exists()
        attempt = execution_attempts_view(await controller.read_projection(run_id))[
            lease.execution_id
        ]
        assert attempt.state == "recovered"
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        assert not any(event.event_type == "runner_completion_witnessed" for event in events)
        assert any(event.event_type == "runner_recovery_completed" for event in events)
    finally:
        if runner is not None and runner.child is not None and runner.child.returncode is None:
            runner.child.kill()
            await runner.child.wait()
        await engine.dispose()


@pytest.mark.asyncio
async def test_fresh_sql_restart_after_close_delivery_before_terminal_observation_recovers(
    tmp_path: Path,
) -> None:
    """Stop delivery is not completion evidence when the runner dies before observation."""
    await _exercise_decision_v1_crash_matrix(
        tmp_path,
        "after_staging_pre_witness",
        crash_after_close_delivery=True,
    )


@pytest.mark.asyncio
async def test_ambiguous_close_ack_is_not_resent_after_restart(tmp_path: Path) -> None:
    await _exercise_decision_v1_crash_matrix(
        tmp_path,
        "after_staging_pre_witness",
        crash_during_close_delivery=True,
    )


@pytest.mark.asyncio
async def test_restart_drains_exact_owned_writer_before_recovery_capture(
    tmp_path: Path,
) -> None:
    await _exercise_decision_v1_crash_matrix(
        tmp_path,
        "after_staging_pre_witness",
        surviving_child=True,
    )


@pytest.mark.asyncio
async def test_cancel_signal_commit_is_serialized_with_stage_commit(tmp_path: Path) -> None:
    """A cancel writer racing stage commit receives one durable SQL order."""
    await _exercise_cancellation_commit_race(tmp_path, race_command="stage_runner_submission")


@pytest.mark.asyncio
async def test_cancel_signal_commit_is_serialized_with_finalization_commit(tmp_path: Path) -> None:
    """A cancel writer racing finalization receives one durable SQL order."""
    await _exercise_cancellation_commit_race(tmp_path, race_command="finalize_runner_execution")


@pytest.mark.asyncio
async def test_decision_v1_crash_after_witness_replays_finalization_once(tmp_path: Path) -> None:
    await _exercise_decision_v1_crash_matrix(tmp_path, "after_witness_pre_finalization")


@pytest.mark.asyncio
async def test_decision_v1_lost_checkpoint_rebuilds_stage_and_close_authority(
    tmp_path: Path,
) -> None:
    await _exercise_decision_v1_crash_matrix(
        tmp_path,
        "after_staging_pre_witness",
        lose_projection_checkpoint=True,
    )


@pytest.mark.asyncio
async def test_concurrent_rejection_commands_cannot_exceed_attempt_allowance(
    tmp_path: Path,
) -> None:
    """Three concurrent canonical writes yield exactly two rejection facts."""
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "concurrent-rejection-limit.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "concurrent-rejection-limit"
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "concurrent-rejection-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "concurrent-rejection-artifacts")
        runner = _ConcurrentRejectionCommandRunner(
            controller, sessions, artifacts, lease.execution_id
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )

        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)

        restarted = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        attempt = execution_attempts_view(await restarted.read_projection(run_id))[
            lease.execution_id
        ]
        assert runner.accepted_delivery_count == 2
        assert runner.rejected_delivery_count == 1
        assert len(attempt.decision_answer_rejections) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_managed_submission_racing_final_rejection_is_serialized_in_sqlite(
    tmp_path: Path,
) -> None:
    """Managed stage and a distinct durable rejection have one valid SQL order."""
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "managed-stage-rejection-race.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "managed-stage-rejection-race"
    try:
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": _decision_seed(run_id)}
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "managed-race-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "managed-race-artifacts")
        runner = _ManagedStageRejectionRaceRunner(
            controller, sessions, artifacts, lease.execution_id
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )

        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)

        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        attempt = execution_attempts_view(await controller.read_projection(run_id))[
            lease.execution_id
        ]
        rejection_count = len(attempt.decision_answer_rejections)
        staged = [
            event
            for event in events
            if event.event_type == "runner_submission_staged"
            and event.payload.get("execution_id") == lease.execution_id
        ]
        assert (rejection_count, bool(staged)) in {(1, True), (2, False)}
        if rejection_count == 2:
            assert runner.stage_rejected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rejection_budget_survives_redelivery_restart_recovery_and_replays_receipts(
    tmp_path: Path,
) -> None:
    """D1/redelivery/restart/D2 remains one execution with two replayable receipts."""
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "decision-budget.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "decision-rejection-budget"
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "decision-budget-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner = _RejectionBudgetDecisionRunner(controller, sessions, artifacts, lease.execution_id)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )

        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)

        requested = await controller.read_projection(run_id)
        requested_attempt = execution_attempts_view(requested)[lease.execution_id]
        assert requested_attempt.state == "recovered"
        assert requested_attempt.recovery_reason == "submission_repair_exhausted"
        assert runner.authored_delivery_count == 2
        assert runner.rejection_stop_calls == 1
        assert len(runner.acknowledgements) == 3
        assert (
            runner.acknowledgements[0].failure_diagnostic
            == runner.acknowledgements[1].failure_diagnostic
        )
        assert runner.acknowledgements[0].failure_diagnostic is not None
        assert runner.acknowledgements[0].failure_diagnostic.next_action == "correct_answer"
        assert runner.acknowledgements[2].failure_diagnostic is not None
        assert runner.acknowledgements[2].failure_diagnostic.next_action == "stop"

        restarted_controller = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        restarted_executor = GraphDispatchExecutor(
            sessions,
            restarted_controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    AssertionError("budget recovery must not create a third runner")
                ),
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )
        dispatcher = OutboxDispatcher(
            sessions, restarted_executor, FakeClock(), retry_jitter_seconds=0
        )
        report = await recover(sessions, dispatcher, run_id=run_id)
        await reconcile_runtime(restarted_controller, restarted_executor, report, dispatcher)
        await dispatcher.dispatch_pending(
            run_id=run_id,
            allowed_kinds=frozenset({"snapshot_publish", "runner_recovery"}),
        )

        recovered = await restarted_controller.read_projection(run_id)
        attempts = execution_attempts_view(recovered)
        assert tuple(attempts) == (lease.execution_id,)
        rejection_facts = attempts[lease.execution_id].decision_answer_rejections
        assert len(rejection_facts) == 2
        assert rejection_facts[0].answer_sha256 == rejection_facts[1].answer_sha256
        assert rejection_facts[0].delivery_id != rejection_facts[1].delivery_id
        assert all(item.decision_answer_receipt_ref is not None for item in rejection_facts)
        assert attempts[lease.execution_id].state == "recovered"
        assert node_states_view(recovered)["planner-plan"] == "failed"
        assert leases_view(recovered)[lease.lease_id].state == "revoked"

        for index, rejection in enumerate(rejection_facts, start=1):
            replay_engine = create_engine(tmp_path / f"replay-{index}.db")
            await init_db(replay_engine)
            try:
                replay = await replay_decision_answer_receipt(
                    artifact_store=artifacts,
                    evidence_ref=StoredArtifactRef.model_validate(
                        rejection.decision_answer_receipt_ref
                    ),
                    authorization_session_factory=sessions,
                    isolated_session_factory=create_session_factory(replay_engine),
                    run_id=run_id,
                    worktree_path=resolve_orchestrator_source_root(),
                    clock=FakeClock(),
                    id_gen=SequentialIdGenerator(),
                )
            finally:
                await replay_engine.dispose()
            assert replay.original_status == "rejected"

        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
            current_position = await GraphEventStore(session).current_position(run_id)
            explicit_retry = graph_event(
                "node_state_changed",
                {
                    "node_id": "planner-plan",
                    "new_state": "ready",
                    "trigger": "explicit_operator_retry_fixture",
                    "attempt_number": 2,
                },
                position=current_position + 1,
            ).model_copy(update={"run_id": run_id})
            await GraphEventStore(session).append_events(run_id, current_position, [explicit_retry])
            await session.commit()
        assert sum(event.event_type == "decision_answer_rejected" for event in events) == 2
        budget_error = next(
            event
            for event in events
            if event.event_type == "decision_answer_rejected"
            and event.payload["failure_diagnostic"]["category"] == "budget_exhaustion"
        )
        assert budget_error.payload["failure_diagnostic"]["next_action"] == "stop"
        assert budget_error.payload["failure_diagnostic"]["correction_allowed"] is False

        retry_controller = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        retry_scheduled = await retry_controller.handle_command(
            run_id,
            current_position + 1,
            "schedule_tick",
            {"base_snapshot_id": "explicit-retry-base", "max_grants": 1},
        )
        retry_item = next(
            item for item in retry_scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        runner_factory_calls: list[str] = []

        def forbidden_retry_runner(*_args: Any, **_kwargs: Any) -> _DecisionRunner:
            runner_factory_calls.append("created")
            return runner

        retry_executor = GraphDispatchExecutor(
            sessions,
            retry_controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=forbidden_retry_runner,
            ),
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "missing-retry-receipts"),
        )
        await retry_executor.dispatch(retry_item)
        assert runner_factory_calls == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_conflicting_delivery_stops_runner_without_new_effects_and_survives_restart(
    tmp_path: Path,
) -> None:
    """One delivery identity cannot carry different content across a restart."""
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "decision-delivery-conflict.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "decision-delivery-conflict"
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "decision-conflict-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner = _ConflictingDeliveryDecisionRunner(
            controller, sessions, artifacts, lease.execution_id
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )

        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)

        assert runner.rejection_stop_calls == 1
        assert len(runner.acknowledgements) == 2
        assert runner.acknowledgements[0].failure_diagnostic is not None
        assert runner.acknowledgements[0].failure_diagnostic.next_action == "correct_answer"
        conflict = runner.acknowledgements[1].failure_diagnostic
        assert conflict is not None
        assert conflict.category == "stale_binding"
        assert conflict.next_action == "refresh_binding"
        assert conflict.correction_allowed is False

        restarted_controller = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        restarted = await restarted_controller.read_projection(run_id)
        attempt = execution_attempts_view(restarted)[lease.execution_id]
        assert attempt.state == "recovered"
        assert attempt.recovery_reason == "submission_format_rejected"
        assert len(attempt.decision_answer_rejections) == 1
        assert not [
            record
            for record in output_record_payloads_view(restarted).values()
            if record.record_type == "decision_answer"
        ]

        restarted_executor = GraphDispatchExecutor(
            sessions,
            restarted_controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    AssertionError("delivery conflict recovery must not restart the runner")
                ),
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )
        dispatcher = OutboxDispatcher(
            sessions, restarted_executor, FakeClock(), retry_jitter_seconds=0
        )
        report = await recover(sessions, dispatcher, run_id=run_id)
        await reconcile_runtime(restarted_controller, restarted_executor, report, dispatcher)
        await dispatcher.dispatch_pending(
            run_id=run_id,
            allowed_kinds=frozenset({"snapshot_publish", "runner_recovery"}),
        )

        recovered = await restarted_controller.read_projection(run_id)
        assert execution_attempts_view(recovered)[lease.execution_id].state == "recovered"
        assert node_states_view(recovered)["planner-plan"] == "failed"
        assert (
            len(execution_attempts_view(recovered)[lease.execution_id].decision_answer_rejections)
            == 1
        )
        assert not [
            record
            for record in output_record_payloads_view(recovered).values()
            if record.record_type == "decision_answer"
        ]
    finally:
        await engine.dispose()


async def _exercise_noncorrectable_decision_recovery(
    tmp_path: Path,
    *,
    failure_kind: str,
    recovery_reason: str,
    category: str,
    next_action: str,
) -> None:
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    engine = create_engine(tmp_path / "environment-rejection.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    controller = GraphController(
        sessions,
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    run_id = "decision-environment-rejection"
    try:
        seeded = await controller.handle_command(
            run_id,
            0,
            "seed_compiled_events",
            {"events": _decision_seed(run_id)},
        )
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {"base_snapshot_id": "decision-environment-base", "max_grants": 1},
        )
        dispatch_item = next(
            item for item in scheduled.outbox_items if item.kind == "agent_dispatch"
        )
        projection = await controller.read_projection(run_id)
        lease = next(
            lease for lease in leases_view(projection).values() if lease.node_id == "planner-plan"
        )
        assert lease.execution_id is not None
        artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
        runner_type = (
            _EnvironmentRejectedDecisionRunner
            if failure_kind == "environment"
            else _ProcessFailedDecisionRunner
        )
        runner = runner_type(
            controller,
            sessions,
            artifacts,
            lease.execution_id,
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                runner_builder=lambda *_args, **_kwargs: runner,
            ),
            worktree_path=worktree,
            artifact_store=artifacts,
        )

        await executor.dispatch(dispatch_item)
        await executor.wait_for_all(timeout_seconds=10)

        requested_projection = await controller.read_projection(run_id)
        attempt = execution_attempts_view(requested_projection)[lease.execution_id]
        assert attempt.state == "recovered"
        assert attempt.recovery_reason == recovery_reason

        dispatcher = OutboxDispatcher(sessions, executor, FakeClock(), retry_jitter_seconds=0)
        await dispatcher.dispatch_pending(
            run_id=run_id,
            allowed_kinds=frozenset({"snapshot_publish"}),
        )
        await dispatcher.dispatch_pending(
            run_id=run_id,
            allowed_kinds=frozenset({"runner_recovery"}),
        )

        recovered = await controller.read_projection(run_id)
        assert execution_attempts_view(recovered)[lease.execution_id].state == "recovered"
        assert node_states_view(recovered)["planner-plan"] == "failed"
        assert leases_view(recovered)[lease.lease_id].state == "revoked"
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
            public_errors = list(
                (
                    await session.execute(
                        select(EventV2Model).where(EventV2Model.event_type == "agent_error")
                    )
                ).scalars()
            )
        public_error = next(
            payload
            for event in public_errors
            if isinstance(payload := json.loads(event.payload), dict)
            and payload.get("execution_id") == lease.execution_id
        )
        diagnostic = public_error["failure_diagnostic"]
        assert diagnostic["category"] == category
        assert diagnostic["next_action"] == next_action
        assert diagnostic["correction_allowed"] is False
        assert not any(event.event_type == "decision_answer_rejected" for event in events)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_noncorrectable_environment_rejection_enters_and_completes_recovery(
    tmp_path: Path,
) -> None:
    await _exercise_noncorrectable_decision_recovery(
        tmp_path,
        failure_kind="environment",
        recovery_reason="validation_environment_blocked",
        category="infrastructure_environment",
        next_action="resolve_environment",
    )


@pytest.mark.asyncio
async def test_noncorrectable_runner_failure_enters_and_completes_recovery(
    tmp_path: Path,
) -> None:
    await _exercise_noncorrectable_decision_recovery(
        tmp_path,
        failure_kind="runner",
        recovery_reason="runner_died",
        category="execution",
        next_action="retry_or_recover",
    )
