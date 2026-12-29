"""Runner-facing rejection behavior for general submission coordination."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field, replace
from inspect import isawaitable
from typing import Any
import pytest

from orchestrator.config import FailureDiagnostic
from orchestrator.graph import (
    MAX_CALLBACK_BYTES,
    DecisionAnswerRejectionValue,
    GraphProjection,
    ProjectionCheckpointCodecError,
    canonical_callback_payload_bytes,
    initial_projection,
)
from orchestrator.graph_runtime import (
    DecisionAnswerBudgetExhaustedError,
    DecisionAnswerDeliveryConflictError,
    GraphDispatchContext,
)
from orchestrator.graph_runtime.general_submission import (
    ExecutionSubmissionCoordinator,
    GeneralSubmissionOrchestrator,
)
from orchestrator.graph_runtime.decision_submission import submission_delivery_id
from orchestrator.graph_runtime.dispatch import _AgentExecutionSession
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    SubmissionOutputContract,
    SubmissionRejectedError,
    submission_rejection_requires_stop,
)


class _Runtime:
    def __init__(self, acknowledgement: SubmissionAcknowledgement | None = None) -> None:
        self.acknowledgement = acknowledgement
        self.requires_patch = False
        self.projection = initial_projection()
        self.close_delivery_states: list[str] = []

    def submission_contract(self, _context: GraphDispatchContext) -> None:
        return None

    def requires_graph_patch_before_submit(self, _context: GraphDispatchContext) -> bool:
        return self.requires_patch

    async def read_submission_acknowledgement(
        self, _context: GraphDispatchContext
    ) -> SubmissionAcknowledgement | None:
        return self.acknowledgement

    async def read_projection(self, _run_id: str) -> GraphProjection:
        return self.projection

    async def staged_close_request(
        self, _context: GraphDispatchContext
    ) -> RunnerExecutionCloseRequest:
        return RunnerExecutionCloseRequest(
            execution_id="execution-1",
            close_request_id="close:execution-1:stage-1",
            remaining_seconds=120,
        )

    async def record_close_delivery(
        self,
        _context: GraphDispatchContext,
        _close_request_id: str,
        state: str,
        *,
        transport_session_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        del transport_session_id, reason
        self.close_delivery_states.append(state)


class _ExistingGeneralRuntime(_Runtime):
    def __init__(
        self, acknowledgement: SubmissionAcknowledgement, *, receipt_state: str = "staged"
    ) -> None:
        super().__init__(acknowledgement)
        self.receipt_state = receipt_state
        self.file_state_baselines = {"execution-1": object()}
        self.worktree_execution_lock = asyncio.Lock()
        self.artifact_store = object()
        self.boundary_calls: list[str] = []
        self.frozen_records = [
            {"record_kind": "semantic_artifact", "value": {"answer": "original"}}
        ]

    def submission_contract(self, _context: GraphDispatchContext) -> SubmissionContract:
        return SubmissionContract(
            outputs=(
                SubmissionOutputContract(
                    port="answer",
                    schema_name="Answer",
                    content_json_schema={"type": "object"},
                ),
            )
        )

    def semantic_output_records(
        self, _context: GraphDispatchContext, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        return [{"record_kind": "semantic_artifact", "value": args["outputs"]}]

    def output_records_for_submit(
        self, _context: GraphDispatchContext, _grades: list[Any]
    ) -> list[dict[str, object]]:
        return []

    def declared_output_contract_error(
        self, _context: GraphDispatchContext, _records: list[dict[str, object]]
    ) -> str | None:
        return None

    async def current_position(self, _run_id: str) -> int:
        return 1

    async def controller_ready_semantic_records(
        self,
        records: list[dict[str, object]],
        _projection: Any,
        _store: Any,
    ) -> list[dict[str, object]]:
        return records

    async def run_worktree_boundary(self, operation: Any, *args: Any, **_kwargs: Any) -> Any:
        self.boundary_calls.append(operation.__name__)
        result = operation(*args)
        return await result if isawaitable(result) else result

    async def resolve_staged_callback_payload(
        self, _run_id: str, _execution_id: str, *, worktree_lock_held: bool
    ) -> dict[str, Any]:
        assert worktree_lock_held
        return {"output_records": self.frozen_records}

    def requires_submission_quality_gate(self, _context: GraphDispatchContext) -> bool:
        return False

    async def submit_override(
        self,
        _context: GraphDispatchContext,
        _grades: list[Any],
        _records: list[dict[str, object]] | None,
    ) -> tuple[bool, SubmissionAcknowledgement | None]:
        return False, None

    async def staged_close_request(
        self, _context: GraphDispatchContext
    ) -> RunnerExecutionCloseRequest:
        if self.receipt_state == "staged":
            raise ValueError("staged execution close deadline expired before delivery")
        raise ValueError("durably staged execution is missing its close obligation")


class _RacingExistingRuntime(_ExistingGeneralRuntime):
    def __init__(self, acknowledgement: SubmissionAcknowledgement) -> None:
        super().__init__(acknowledgement)
        self.receipt_reads = 0

    async def read_submission_acknowledgement(
        self, _context: GraphDispatchContext
    ) -> SubmissionAcknowledgement | None:
        self.receipt_reads += 1
        return None if self.receipt_reads == 1 else self.acknowledgement


class _DecisionSubmission:
    async def submit(
        self,
        _context: GraphDispatchContext,
        _submission: object,
        *,
        on_existing_receipt: Any = None,
    ) -> None:
        del on_existing_receipt
        raise AssertionError("ordinary worker submission must not use the decision orchestrator")


class _RejectedGeneralSubmission:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.accepted_records = 0

    async def submit(
        self,
        _context: GraphDispatchContext,
        _grades: list[tuple[str, str, str | None]],
        _records: list[dict[str, object]] | None,
        *,
        on_existing_receipt: Any = None,
    ) -> None:
        del on_existing_receipt
        raise self.error


class _AcceptedGeneralSubmission:
    def __init__(self) -> None:
        self.calls: list[tuple[list[Any], list[dict[str, object]] | None]] = []

    async def submit(
        self,
        _context: GraphDispatchContext,
        grades: list[Any],
        records: list[dict[str, object]] | None,
        *,
        on_existing_receipt: Any = None,
    ) -> SubmissionAcknowledgement:
        del on_existing_receipt
        self.calls.append((grades, records))
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="staged",
            execution_id="execution-1",
        )


@dataclass
class _State:
    grades: list[tuple[str, str, str | None]] = field(default_factory=list)
    submitted_callback: bool = False
    submission_acknowledgement: SubmissionAcknowledgement | None = None
    first_submission_rejection_category: str | None = None
    first_submission_rejection_detail: str | None = None
    submission_rejection_categories: set[str] = field(default_factory=set)
    latest_submission_rejection: SubmissionAcknowledgement | None = None
    decision_answer_budget_exhausted: bool = False
    graph_patch_submitted: bool = False
    graph_patch_accepted: bool = False
    graph_successor_accepted: bool = False
    graph_finalization_accepted: bool = False
    close_delivery: RunnerExecutionCloseDelivery | None = None
    stopped: list[SubmissionAcknowledgement] = field(default_factory=list)

    async def stop_runner_after_noncorrectable_rejection(
        self, acknowledgement: SubmissionAcknowledgement
    ) -> None:
        if submission_rejection_requires_stop(acknowledgement):
            self.stopped.append(acknowledgement)


class _TerminalRunner:
    def __init__(self) -> None:
        self.close_calls = 0
        self.close_requests: list[RunnerExecutionCloseRequest] = []

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_terminal_answer_completion(self) -> None:
        self.close_calls += 1

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self.close_calls += 1
        self.close_requests.append(request)
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id="scripted-turn",
            disposition="stop_sent",
        )


def _context() -> GraphDispatchContext:
    return GraphDispatchContext(
        run_id="run-1",
        node_id="worker-1",
        node_kind="worker",
        node_role="worker",
        node_payload={"node_id": "worker-1", "kind": "worker", "role": "worker"},
        requirements=[],
        worktree_path="/tmp/worktree",
        lease_id="lease-1",
        lease_generation=1,
        execution_id="execution-1",
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
        graph_projection=initial_projection(),
        graph_events=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "category", "next_action", "budget_exhausted"),
    [
        (
            DecisionAnswerBudgetExhaustedError(execution_id="execution-1", budget=2, observed=2),
            "budget_exhaustion",
            "stop",
            True,
        ),
        (
            DecisionAnswerDeliveryConflictError("delivery identity reused with new content"),
            "stale_binding",
            "refresh_binding",
            False,
        ),
    ],
)
async def test_typed_decision_rejection_survives_runner_facing_coordinator(
    error: ValueError,
    category: str,
    next_action: str,
    budget_exhausted: bool,
) -> None:
    general = _RejectedGeneralSubmission(error)
    state = _State()
    coordinator = ExecutionSubmissionCoordinator(
        _Runtime(),
        _DecisionSubmission(),
        general,
    )

    with pytest.raises(SubmissionRejectedError) as rejected:
        await coordinator.submit(_context(), state, object(), None, managed=False)

    acknowledgement = rejected.value.acknowledgement
    assert acknowledgement.failure_diagnostic is not None
    assert acknowledgement.failure_diagnostic.category == category
    assert acknowledgement.failure_diagnostic.next_action == next_action
    assert acknowledgement.failure_diagnostic.correction_allowed is False
    assert submission_rejection_requires_stop(acknowledgement) is True
    assert state.stopped == [acknowledgement]
    assert state.decision_answer_budget_exhausted is budget_exhausted
    assert general.accepted_records == 0


@pytest.mark.asyncio
async def test_rehydrated_managed_general_rejections_enforce_delivery_receipts_and_budget() -> None:
    runtime = _Runtime()
    coordinator = ExecutionSubmissionCoordinator(
        runtime,
        _DecisionSubmission(),
        _AcceptedGeneralSubmission(),
    )
    context = _context()
    state = _State()
    diagnostic = FailureDiagnostic(
        category="answer_validation",
        code="answer.invalid",
        message="invalid typed output",
        next_action="correct_answer",
        correction_allowed=True,
    )
    original = SubmissionInvocation(
        execution_id="execution-1",
        answer_attempt_id="attempt-1",
        transport_channel="codex_dynamic_tool",
        transport_session_id="thread-1:turn-1",
        transport_request_id="request-1",
        arguments={"outputs": {"answer": "invalid"}},
    )
    payload_hash = hashlib.sha256(canonical_callback_payload_bytes(original.arguments)).hexdigest()
    rejection = DecisionAnswerRejectionValue(
        execution_id=original.execution_id,
        node_id="worker-1",
        lease_id="lease-1",
        lease_generation=1,
        answer_attempt_id=original.answer_attempt_id,
        delivery_id=submission_delivery_id(original),
        transport_channel=original.transport_channel,
        transport_session_id=original.transport_session_id,
        transport_request_id=original.transport_request_id,
        answer_sha256=payload_hash,
        failure_diagnostic=diagnostic,
        position=4,
    )
    second = original.model_copy(
        update={
            "answer_attempt_id": "attempt-2",
            "transport_request_id": "request-2",
            "transport_session_id": "thread-1:turn-2",
        }
    )
    second_rejection = rejection.model_copy(
        update={
            "answer_attempt_id": second.answer_attempt_id,
            "delivery_id": submission_delivery_id(second),
            "transport_request_id": second.transport_request_id,
            "transport_session_id": second.transport_session_id,
            "position": 5,
        }
    )
    restored = initial_projection().model_dump(mode="python")
    restored["execution"]["attempts_by_execution_id"] = {
        "execution-1": {
            "execution_id": "execution-1",
            "state": "baseline_captured",
            "baseline_snapshot_id": "baseline-1",
            "baseline_tree_sha": "a" * 40,
            "baseline_boundary_hash": "b" * 64,
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "decision_answer_rejections": [
                rejection.model_dump(mode="python"),
                second_rejection.model_dump(mode="python"),
            ],
        }
    }
    runtime.projection = GraphProjection.model_validate(restored)

    with pytest.raises(SubmissionRejectedError) as same_delivery:
        await coordinator._check_general_rejection_budget(context, original, state)
    assert same_delivery.value.acknowledgement.failure_diagnostic == diagnostic

    changed_delivery_content = original.model_copy(
        update={"arguments": {"outputs": {"answer": "changed"}}}
    )
    with pytest.raises(DecisionAnswerDeliveryConflictError):
        await coordinator._check_general_rejection_budget(context, changed_delivery_content, state)

    third = second.model_copy(
        update={
            "answer_attempt_id": "attempt-3",
            "transport_request_id": "request-3",
            "transport_session_id": "thread-1:turn-3",
        }
    )
    with pytest.raises(DecisionAnswerBudgetExhaustedError):
        await coordinator._check_general_rejection_budget(context, third, state)
    assert state.decision_answer_budget_exhausted is True


@pytest.mark.asyncio
async def test_oversized_managed_envelope_returns_bounded_uncounted_transport_rejection() -> None:
    runtime = _Runtime()
    coordinator = ExecutionSubmissionCoordinator(
        runtime,
        _DecisionSubmission(),
        _AcceptedGeneralSubmission(),
    )
    state = _State()
    invocation = SubmissionInvocation(
        execution_id="execution-1",
        answer_attempt_id="oversized-envelope",
        transport_channel="in_process",
        transport_session_id="run-1:execution-1",
        transport_request_id="oversized-envelope",
        arguments={"outputs": {"answer": "x" * (MAX_CALLBACK_BYTES + 1)}},
    )

    with pytest.raises(SubmissionRejectedError) as rejected:
        await coordinator.submit(
            _context(),
            state,
            object(),
            invocation,
            managed=True,
        )

    acknowledgement = rejected.value.acknowledgement
    assert acknowledgement.rejection_category == "submission_format_rejected"
    assert acknowledgement.failure_diagnostic is not None
    assert acknowledgement.failure_diagnostic.category == "infrastructure_environment"
    assert acknowledgement.failure_diagnostic.code == "submission.transport_envelope_rejected"
    assert len(acknowledgement.message) <= 4_096
    assert state.decision_answer_budget_exhausted is False


@pytest.mark.asyncio
async def test_plain_general_submit_requests_terminal_close_after_staging() -> None:
    runtime = _Runtime()
    general = _AcceptedGeneralSubmission()
    runner = _TerminalRunner()
    coordinator = ExecutionSubmissionCoordinator(runtime, _DecisionSubmission(), general)

    acknowledgement = await coordinator.submit(_context(), _State(), runner, None, managed=True)

    assert acknowledgement.disposition == "durably_staged"
    assert general.calls
    assert runner.close_calls == 1


@pytest.mark.asyncio
async def test_conflicting_general_resubmit_is_rejected_instead_of_cached_ack() -> None:
    staged = SubmissionAcknowledgement(
        disposition="durably_staged",
        message="staged original payload",
        execution_id="execution-1",
    )
    runtime = _ExistingGeneralRuntime(staged)
    general = GeneralSubmissionOrchestrator(runtime)
    state = _State(submitted_callback=True, submission_acknowledgement=staged)
    coordinator = ExecutionSubmissionCoordinator(runtime, _DecisionSubmission(), general)

    with pytest.raises(SubmissionRejectedError):
        await coordinator.submit(
            _context(),
            state,
            _TerminalRunner(),
            {"outputs": {"answer": "different"}},
            managed=True,
        )

    assert runtime.boundary_calls == ["controller_ready_semantic_records"]


@pytest.mark.asyncio
async def test_identical_general_resubmit_reads_frozen_receipt_without_recapturing_workspace() -> (
    None
):
    staged = SubmissionAcknowledgement(
        disposition="durably_staged",
        message="staged original payload",
        execution_id="execution-1",
    )
    runtime = _ExistingGeneralRuntime(staged)
    coordinator = ExecutionSubmissionCoordinator(
        runtime, _DecisionSubmission(), GeneralSubmissionOrchestrator(runtime)
    )
    state = _State(submitted_callback=True, submission_acknowledgement=staged)
    runner = _TerminalRunner()

    acknowledgement = await coordinator.submit(
        _context(), state, runner, {"outputs": {"answer": "original"}}, managed=True
    )

    assert acknowledgement == staged
    assert runtime.boundary_calls == ["controller_ready_semantic_records"]
    assert runtime.close_delivery_states == []
    assert runner.close_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_state", ["staged", "witnessed", "finalized", "recovery"])
async def test_exact_general_receipt_after_response_loss_never_reenters_close_delivery(
    receipt_state: str,
) -> None:
    staged = SubmissionAcknowledgement(
        disposition=(
            "finalized_accepted"
            if receipt_state == "finalized"
            else "rejected"
            if receipt_state == "recovery"
            else "durably_staged"
        ),
        message=f"canonical {receipt_state} receipt",
        execution_id="execution-1",
    )
    runtime = _ExistingGeneralRuntime(staged, receipt_state=receipt_state)
    runner = _TerminalRunner()
    coordinator = ExecutionSubmissionCoordinator(
        runtime, _DecisionSubmission(), GeneralSubmissionOrchestrator(runtime)
    )
    # A fresh callback session has lost its first response. The durable receipt
    # can be read after staging, witnessing, finalization, or recovery.
    state = _State()
    acknowledgement = await coordinator.submit(
        _context(), state, runner, {"outputs": {"answer": "original"}}, managed=True
    )

    assert acknowledgement == staged
    assert state.submission_acknowledgement == staged
    assert runtime.close_delivery_states == []
    assert runner.close_requests == []
    assert runtime.boundary_calls == ["controller_ready_semantic_records"]


@pytest.mark.asyncio
async def test_exact_general_receipt_with_stale_lease_is_read_only() -> None:
    staged = SubmissionAcknowledgement(
        disposition="durably_staged", message="canonical staged receipt", execution_id="execution-1"
    )
    runtime = _ExistingGeneralRuntime(staged)
    coordinator = ExecutionSubmissionCoordinator(
        runtime, _DecisionSubmission(), GeneralSubmissionOrchestrator(runtime)
    )
    runner = _TerminalRunner()
    stale_context = replace(_context(), lease_id="retired-lease", lease_generation=0)

    acknowledgement = await coordinator.submit(
        stale_context,
        _State(),
        runner,
        {"outputs": {"answer": "original"}},
        managed=True,
    )

    assert acknowledgement == staged
    assert runtime.close_delivery_states == []
    assert runner.close_requests == []


@pytest.mark.asyncio
async def test_receipt_committed_between_coordinator_and_general_reads_skips_close() -> None:
    staged = SubmissionAcknowledgement(
        disposition="durably_staged", message="canonical staged receipt", execution_id="execution-1"
    )
    runtime = _RacingExistingRuntime(staged)
    runner = _TerminalRunner()
    coordinator = ExecutionSubmissionCoordinator(
        runtime, _DecisionSubmission(), GeneralSubmissionOrchestrator(runtime)
    )

    acknowledgement = await coordinator.submit(
        _context(),
        _State(),
        runner,
        {"outputs": {"answer": "original"}},
        managed=True,
    )

    assert runtime.receipt_reads == 2
    assert acknowledgement == staged
    assert runtime.close_delivery_states == []
    assert runner.close_requests == []


@pytest.mark.asyncio
async def test_a_failed_save_is_not_reported_as_a_rejected_answer() -> None:
    failed_save = ProjectionCheckpointCodecError("serialization failed")
    state = _State()
    coordinator = ExecutionSubmissionCoordinator(
        _Runtime(), _DecisionSubmission(), _RejectedGeneralSubmission(failed_save)
    )

    with pytest.raises(ProjectionCheckpointCodecError) as raised:
        await coordinator.submit(_context(), state, _TerminalRunner(), None, managed=True)

    assert raised.value is failed_save
    assert state.latest_submission_rejection is None
    assert state.submission_rejection_categories == set()
    assert state.submitted_callback is False


@pytest.mark.asyncio
async def test_premature_planner_submit_uses_structured_rejection_path() -> None:
    runtime = _Runtime()
    runtime.requires_patch = True
    state = _State()
    coordinator = ExecutionSubmissionCoordinator(
        runtime, _DecisionSubmission(), _AcceptedGeneralSubmission()
    )
    context = replace(_context(), node_kind="planner", node_role="planner")

    with pytest.raises(SubmissionRejectedError):
        await coordinator.submit(context, state, _TerminalRunner(), None, managed=True)

    assert state.latest_submission_rejection is not None
    assert state.submission_rejection_categories == {"submission_format_rejected"}


@pytest.mark.asyncio
async def test_post_stage_session_cannot_invoke_graph_patch_callback() -> None:
    calls: list[dict[str, Any]] = []

    async def request_clarification(*_args: Any) -> str:
        return "pending"

    async def submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    session = _AgentExecutionSession(
        context=_context(),
        runner=_TerminalRunner(),
        managed=True,
        execution_task=None,
        request_clarification=request_clarification,
        on_agent_output=None,
        submit_graph_patch_handler=submit_graph_patch,
    )
    session.submitted_callback = True

    with pytest.raises(ValueError, match="staged"):
        await session.on_submit_graph_patch({"ops": []})

    assert calls == []


def test_direct_submission_invocation_distinguishes_identical_calls_without_mcp_token() -> None:
    async def request_clarification(*_args: Any) -> str:
        return "pending"

    session = _AgentExecutionSession(
        context=_context(),
        runner=_TerminalRunner(),
        managed=True,
        execution_task=None,
        request_clarification=request_clarification,
        on_agent_output=None,
    )
    arguments = {"outputs": {"answer": "same"}}

    first = session.next_submission_invocation(arguments)
    second_call = session.next_submission_invocation(arguments)
    changed = session.next_submission_invocation({"outputs": {"answer": "different"}})

    assert first.transport_channel == "in_process"
    assert first.transport_session_id == "run-1:execution-1"
    assert first.transport_request_id != second_call.transport_request_id
    assert first.answer_attempt_id != second_call.answer_attempt_id
    assert first.transport_request_id != changed.transport_request_id


@pytest.mark.asyncio
async def test_closed_stale_session_cannot_invoke_graph_patch_callback() -> None:
    calls: list[dict[str, Any]] = []

    async def request_clarification(*_args: Any) -> str:
        return "pending"

    async def submit_graph_patch(payload: dict[str, Any]) -> str:
        calls.append(payload)
        return "accepted"

    session = _AgentExecutionSession(
        context=_context(),
        runner=_TerminalRunner(),
        managed=True,
        execution_task=None,
        request_clarification=request_clarification,
        on_agent_output=None,
        submit_graph_patch_handler=submit_graph_patch,
    )
    session.close()

    with pytest.raises(ValueError, match="execution closed"):
        await session.on_submit_graph_patch({"ops": []})

    assert calls == []
