"""Durable runner feedback for non-decision submission redelivery."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import cast

import pytest

from orchestrator.config import FailureDiagnostic
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    SequentialIdGenerator,
    boundary_manifest_hash,
    canonical_callback_payload_bytes,
    execution_attempts_view,
    initial_projection,
)
from orchestrator.graph_runtime import GraphController, GraphDispatchContext, GraphEventStore
from orchestrator.graph_runtime.decision_submission import (
    DecisionSubmissionOrchestrator,
    DecisionSubmissionRuntime,
    submission_delivery_id,
)
from orchestrator.graph_runtime.general_submission import (
    ExecutionSubmissionCoordinator,
    GeneralSubmissionOrchestrator,
    GeneralSubmissionRuntime,
    SubmissionState,
)
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmissionRejectionEvidence,
)
from tests.unit.graph_test_utils import canonical_event_payload


def _event(run_id: str, number: int, event_type: str, payload: dict[str, object]) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"redelivery-{number}",
        run_id=run_id,
        position=-1,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(event_type, payload),
    )


class _StoredRuntime:
    def __init__(self, controller: GraphController) -> None:
        self.controller = controller

    async def read_projection(self, run_id: str):
        return await self.controller.read_projection(run_id)

    async def read_submission_acknowledgement(self, _context: GraphDispatchContext) -> None:
        return None


class _SubmissionState:
    def __init__(self) -> None:
        self.first_submission_rejection_category = None
        self.first_submission_rejection_detail = None
        self.submission_rejection_categories: set[str] = set()
        self.latest_submission_rejection = None
        self.decision_answer_budget_exhausted = False

    async def stop_runner_after_noncorrectable_rejection(
        self, _acknowledgement: SubmissionAcknowledgement
    ) -> None:
        return None


@pytest.mark.asyncio
async def test_nondecision_duplicate_returns_stored_check_failure_feedback() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "nondecision-rejection-redelivery"
    invocation = SubmissionInvocation(
        execution_id="execution-1",
        answer_attempt_id="answer-1",
        transport_channel="codex_dynamic_tool",
        transport_session_id="thread-1:turn-1",
        transport_request_id="request-1",
        arguments={"outputs": {"result": "wrong"}},
    )
    diagnostic = FailureDiagnostic(
        category="candidate_check",
        code="candidate.check_failed",
        message="candidate check failed",
        next_action="correct_candidate",
        correction_allowed=True,
    )
    evidence = SubmissionRejectionEvidence(
        category="candidate_check_failed",
        command="grep -q ready README.md",
        exit_code=1,
        final_diagnostic="README.md lacks ready",
    )
    tree_sha = "a" * 40
    events = [
        _event(run_id, 0, "run_lifecycle_changed", {"to_state": "active"}),
        _event(
            run_id,
            1,
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "role": "builder", "state": "running"},
        ),
        _event(
            run_id,
            2,
            "lease_granted",
            {
                "lease_id": "lease-1",
                "node_id": "worker-1",
                "generation": 1,
                "execution_id": "execution-1",
                "base_snapshot_id": "baseline",
            },
        ),
        _event(
            run_id,
            3,
            "runner_baseline_recorded",
            {
                "execution_id": "execution-1",
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "baseline_snapshot_id": "baseline",
                "baseline_tree_sha": tree_sha,
                "entries": [],
                "boundary_hash": boundary_manifest_hash(tree_sha, []),
                "cache_roots": [],
            },
        ),
        _event(
            run_id,
            4,
            "decision_answer_rejected",
            {
                "execution_id": "execution-1",
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "answer_attempt_id": invocation.answer_attempt_id,
                "delivery_id": submission_delivery_id(invocation),
                "transport_channel": invocation.transport_channel,
                "transport_session_id": invocation.transport_session_id,
                "transport_request_id": invocation.transport_request_id,
                "answer_sha256": hashlib.sha256(
                    canonical_callback_payload_bytes(invocation.arguments)
                ).hexdigest(),
                "failure_diagnostic": diagnostic.model_dump(mode="json"),
                "rejection_evidence": evidence.model_dump(mode="json"),
            },
        ),
    ]
    try:
        async with sessions() as session:
            async with session.begin():
                await GraphEventStore(session).append_events(run_id, 0, events)

        controller = GraphController(sessions, FakeClock(), SequentialIdGenerator())
        runtime = cast(GeneralSubmissionRuntime, _StoredRuntime(controller))
        coordinator = ExecutionSubmissionCoordinator(
            runtime,
            DecisionSubmissionOrchestrator(
                cast(DecisionSubmissionRuntime[GraphDispatchContext], controller)
            ),
            GeneralSubmissionOrchestrator(runtime),
        )
        context = GraphDispatchContext(
            run_id=run_id,
            node_id="worker-1",
            node_kind="worker",
            node_role="builder",
            node_payload={"node_id": "worker-1", "kind": "worker", "role": "builder"},
            requirements=[],
            worktree_path="/tmp/nondecision-rejection-redelivery",
            lease_id="lease-1",
            lease_generation=1,
            execution_id="execution-1",
            base_snapshot_id="baseline",
            dispatch_event_id="dispatch-1",
            graph_projection=initial_projection(),
            graph_events=[],
        )
        state = _SubmissionState()
        with pytest.raises(SubmissionRejectedError) as caught:
            await coordinator.submit(
                context, cast(SubmissionState, state), object(), invocation, managed=True
            )

        acknowledgement = caught.value.acknowledgement
        assert acknowledgement.rejection_category == "candidate_check_failed"
        assert acknowledgement.rejection_evidence == evidence
        assert acknowledgement.failure_diagnostic == diagnostic
        assert state.first_submission_rejection_category == "candidate_check_failed"

        conflicting_delivery = invocation.model_copy(
            update={"arguments": {"outputs": {"result": "different"}}}
        )
        with pytest.raises(SubmissionRejectedError) as conflict:
            await coordinator.submit(
                context,
                cast(SubmissionState, _SubmissionState()),
                object(),
                conflicting_delivery,
                managed=True,
            )
        assert conflict.value.acknowledgement.failure_diagnostic is not None
        assert conflict.value.acknowledgement.failure_diagnostic.category == "stale_binding"
        projection = await controller.read_projection(run_id)
        assert (
            len(execution_attempts_view(projection)["execution-1"].decision_answer_rejections) == 1
        )
        async with sessions() as session:
            assert len(await GraphEventStore(session).read_run(run_id)) == len(events)
    finally:
        await engine.dispose()
