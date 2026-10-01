from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import FailureDiagnostic
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    DecisionAnswerRejectionPayload,
    EventEnvelope,
    FakeClock,
    GraphProjection,
    StoredArtifactRef,
    canonical_callback_payload_bytes,
    execution_attempts_view,
    initial_projection,
    reduce_event,
)
from orchestrator.graph_runtime.decision_submission import (
    DecisionSubmissionOrchestrator,
    submission_delivery_id,
)
from orchestrator.graph_runtime.dispatch import GraphDispatchContext
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import (
    SubmissionInvocation,
    SubmissionRejectionEvidence,
    SubmissionRejectedError,
)


@dataclass
class _CheckpointReader:
    checkpoint_json: str

    async def read_projection(self, _run_id: str) -> GraphProjection:
        return GraphProjection.model_validate_json(self.checkpoint_json)


@dataclass
class _ReplayRuntime:
    controller: _CheckpointReader
    artifact_store: FilesystemArtifactStore
    file_state_baselines: dict[str, Any]
    worktree_execution_lock: asyncio.Lock


@pytest.mark.parametrize(
    ("category", "diagnostic_category", "final_diagnostic"),
    [
        (
            "candidate_check_failed",
            "candidate_check",
            "test tests/test_api.py::test_create failed: expected 201, got 500",
        ),
        (
            "validation_environment_blocked",
            "infrastructure_environment",
            "npm ci could not resolve a package from the accepted lockfile",
        ),
        (
            None,
            "infrastructure_environment",
            "historical rejection without a retained semantic category",
        ),
    ],
)
@pytest.mark.asyncio
async def test_duplicate_rejection_replays_original_typed_outcome_from_checkpoint(
    tmp_path: Path,
    category: str | None,
    diagnostic_category: str,
    final_diagnostic: str,
) -> None:
    arguments = {"outputs": {"decision": {"answer": "same delivery"}}}
    submission = SubmissionInvocation(
        execution_id="execution-1",
        answer_attempt_id="attempt-1",
        transport_channel="codex_dynamic_tool",
        transport_session_id="session-1",
        transport_request_id="request-1",
        arguments=arguments,
    )
    answer_hash = hashlib.sha256(canonical_callback_payload_bytes(arguments)).hexdigest()
    evidence = (
        SubmissionRejectionEvidence(
            category=category,
            command="npm ci",
            command_source="package-lock.json",
            exit_code=1 if category == "candidate_check_failed" else None,
            timed_out=False,
            failed_test_ids=("tests/test_api.py::test_create",)
            if category == "candidate_check_failed"
            else (),
            final_diagnostic=final_diagnostic,
        )
        if category is not None
        else None
    )
    diagnostic = FailureDiagnostic(
        category=diagnostic_category,
        code=f"submit.{category or 'historical'}",
        message=final_diagnostic,
        next_action=(
            "correct_answer" if category == "candidate_check_failed" else "resolve_environment"
        ),
        correction_allowed=(category == "candidate_check_failed"),
    )
    receipt_ref = StoredArtifactRef(
        artifact_id="missing-protected-receipt",
        content_hash="sha256:" + "a" * 64,
        size_bytes=0,
        media_type="application/json",
        encoding="utf-8",
        storage_uri="artifact://sha256/" + "a" * 64,
    )
    rejection_payload = DecisionAnswerRejectionPayload(
        execution_id=submission.execution_id,
        node_id="worker-1",
        lease_id="lease-1",
        lease_generation=1,
        answer_attempt_id=submission.answer_attempt_id,
        delivery_id=submission_delivery_id(submission),
        transport_channel=submission.transport_channel,
        transport_session_id=submission.transport_session_id,
        transport_request_id=submission.transport_request_id,
        answer_sha256=answer_hash,
        failure_diagnostic=diagnostic,
        decision_answer_receipt_ref=receipt_ref,
        rejection_evidence=evidence,
    )

    # Replay the actual durable event, then encode/decode the resulting
    # projection as a checkpoint before simulating transport redelivery.
    initial = initial_projection()
    restored = initial.model_dump(mode="python")
    restored["execution"]["attempts_by_execution_id"] = {
        submission.execution_id: {
            "execution_id": submission.execution_id,
            "state": "baseline_captured",
            "baseline_snapshot_id": "baseline-1",
            "baseline_tree_sha": "a" * 40,
            "baseline_boundary_hash": "b" * 64,
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
        }
    }
    seeded = GraphProjection.model_validate(restored)
    event = EventEnvelope(
        event_id="decision-answer-rejected-1",
        run_id="run-1",
        position=1,
        event_type="decision_answer_rejected",
        schema_version=1,
        actor=Actor(kind=ActorKind.AGENT, node_id="worker-1"),
        causation_id="record-rejection-1",
        timestamp=FakeClock().now(),
        payload=rejection_payload.model_dump(
            mode="json",
            exclude={"rejection_evidence"} if category is None else set(),
        ),
    )
    projected = reduce_event(seeded, event)
    assert reduce_event(projected, event) == projected
    checkpoint = GraphProjection.model_validate_json(projected.model_dump_json())
    attempt = execution_attempts_view(checkpoint)[submission.execution_id]
    assert len(attempt.decision_answer_rejections) == 1

    context = GraphDispatchContext(
        run_id="run-1",
        node_id="worker-1",
        node_kind="worker",
        node_payload={},
        requirements=[],
        worktree_path=str(tmp_path),
        lease_id="lease-1",
        lease_generation=1,
        execution_id=submission.execution_id,
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
        graph_projection=checkpoint,
        graph_position=event.position,
    )
    runtime = _ReplayRuntime(
        controller=_CheckpointReader(checkpoint.model_dump_json()),
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        file_state_baselines={},
        worktree_execution_lock=asyncio.Lock(),
    )
    orchestrator = DecisionSubmissionOrchestrator(cast(Any, runtime))

    for _ in range(2):
        with pytest.raises(SubmissionRejectedError) as rejected:
            await orchestrator.submit(context, submission, worktree_lock_held=True)
        acknowledgement = rejected.value.acknowledgement
        assert acknowledgement.rejection_category == category
        assert acknowledgement.rejection_evidence == evidence
        assert acknowledgement.failure_diagnostic == diagnostic
        assert final_diagnostic in acknowledgement.message

    after = await runtime.controller.read_projection("run-1")
    after_attempt = execution_attempts_view(after)[submission.execution_id]
    assert len(after_attempt.decision_answer_rejections) == 1


@pytest.mark.asyncio
async def test_rejection_evidence_survives_sqlite_compact_graph_event_reads() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)
    evidence = SubmissionRejectionEvidence(
        category="candidate_check_failed",
        command="uv run pytest tests/test_api.py",
        command_source="acceptance check",
        exit_code=1,
        timed_out=False,
        failed_test_ids=("tests/test_api.py::test_create",),
        final_diagnostic="expected 201, got 500",
    )
    event = EventEnvelope(
        event_id="rejection-retention-1",
        run_id="run-retention",
        position=1,
        event_type="decision_answer_rejected",
        schema_version=1,
        actor=Actor(kind=ActorKind.AGENT, node_id="worker-1"),
        timestamp=FakeClock().now(),
        payload={
            "execution_id": "execution-1",
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "answer_attempt_id": "attempt-1",
            "delivery_id": "b" * 64,
            "transport_channel": "codex_dynamic_tool",
            "transport_session_id": "session-1",
            "transport_request_id": "request-1",
            "answer_sha256": "a" * 64,
            "failure_diagnostic": {
                "category": "candidate_check",
                "code": "submit.candidate_check_failed",
                "message": "expected 201, got 500",
                "next_action": "correct_answer",
                "correction_allowed": True,
            },
            "decision_answer_receipt_ref": None,
            "rejection_evidence": evidence.model_dump(mode="json"),
        },
    )
    projection_data = initial_projection().model_dump(mode="python")
    projection_data["execution"]["attempts_by_execution_id"] = {
        "execution-1": {
            "execution_id": "execution-1",
            "state": "baseline_captured",
            "baseline_snapshot_id": "baseline-1",
            "baseline_tree_sha": "a" * 40,
            "baseline_boundary_hash": "b" * 64,
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
        }
    }
    seeded_projection = GraphProjection.model_validate(projection_data)
    try:
        async with sessions() as session:
            store = GraphEventStore(session)
            await store.append_events(
                "run-retention", 0, [event], authoritative_projection=seeded_projection
            )
            projection_events = await store.read_run_projection("run-retention")
            summary_events = await store.read_run_summary_rebuild("run-retention")

        for retained in (projection_events[0], summary_events[0]):
            decoded = retained.payload["rejection_evidence"]
            assert decoded["category"] == "candidate_check_failed"
            assert decoded["failed_test_ids"] == ["tests/test_api.py::test_create"]
            assert decoded["final_diagnostic"] == "expected 201, got 500"
    finally:
        await engine.dispose()
