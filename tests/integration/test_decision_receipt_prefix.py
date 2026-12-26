"""A late answer must retain replay authority within bounded receipt storage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import EventV2Model, create_engine, create_session_factory
from orchestrator.graph import FakeClock, SequentialIdGenerator, node_payload_view
from orchestrator.graph_runtime import (
    DecisionAnswerReceiptArtifact,
    GraphController,
    GraphEventStore,
    capture_decision_answer_receipt,
    graph_aggregate_id,
    replay_decision_answer_receipt,
)
from tests.integration.test_decision_answer_replay import (
    RUN_ID,
    _capture,
    _prepare,
    _replay,
    _request,
)
from tests.integration.test_decision_recovery_crash_matrix import _decision_seed


@pytest.mark.graph_qualification
async def test_late_staged_receipt_preserves_owner_authority(tmp_path: Path) -> None:
    """The compressed prefix does not depend on the answer's status.

    ``test_decision_answer_replay.py`` replays both statuses after a short prefix.
    """
    source = await _prepare(tmp_path) / "source"
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    engine = create_engine(tmp_path / "authority.db")
    isolated = create_engine(tmp_path / "isolated.db")
    sessions = create_session_factory(engine)
    isolated_sessions = create_session_factory(isolated)
    run_id = RUN_ID
    try:
        request_model, context, position = await _request(artifacts, sessions)
        seed = _decision_seed(run_id)
        template = seed[-1]
        cache_authority_hash = next(
            event.payload["cache_authority_hash"]
            for event in seed
            if event.event_type == "node_created" and event.payload.get("node_id") == "root"
        )
        # Several read batches of events, and more bytes than a plain prefix may hold.
        titles = [
            f"Independent context {index}: " + "retained evidence " * 450
            for index in range(100 - position)
        ]
        padding = [
            template.model_copy(
                update={
                    "event_id": f"context-{index}",
                    "event_type": "node_created",
                    "position": position + index + 1,
                    "payload": {
                        "node_id": f"context-{index}",
                        "kind": "worker",
                        "state": "planned",
                        "title": title,
                        "cache_authority_hash": cache_authority_hash,
                    },
                }
            )
            for index, title in enumerate(titles)
        ]
        async with sessions() as session:
            await GraphEventStore(session).append_events(run_id, position, padding)
            await session.commit()
        position += len(padding)
        answer = {"decision": {"disposition": "proceed", "implementation_notes": "continue"}}
        request = {"outputs": answer}
        public = await capture_decision_answer_receipt(
            artifact_store=artifacts,
            session_factory=sessions,
            run_id=run_id,
            worktree_path=source,
            status="accepted",
            answer_family="batch_decision",
            request=request,
            response="accepted",
            answer=answer,
            question_context=context,
            request_model=request_model,
            answer_attempt_id="attempt-1",
            delivery_id="a" * 64,
            graph_position=position,
            node_id="planner-plan",
        )
        owner = template.model_copy(
            update={
                "event_id": "receipt-owner",
                "event_type": "runner_submission_staged",
                "position": position + 1,
                "payload": {
                    "node_id": "planner-plan",
                    "execution_id": "execution-1",
                    "answer_attempt_id": "attempt-1",
                    "delivery_id": "a" * 64,
                    "answer_sha256": hashlib.sha256(
                        json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest(),
                    "decision_answer_receipt_ref": public.artifact_ref.model_dump(mode="json"),
                },
            }
        )
        async with sessions() as session:
            session.add(
                EventV2Model(
                    aggregate_id=graph_aggregate_id(run_id),
                    version=position + 1,
                    event_type=owner.event_type,
                    payload=owner.model_dump_json(),
                    timestamp=owner.timestamp.isoformat(),
                )
            )
            await session.flush()
            await GraphEventStore(session).append_artifact_references(run_id, [owner])
            await session.commit()
        receipt = DecisionAnswerReceiptArtifact.model_validate_json(
            await artifacts.read(public.artifact_ref)
        )
        assert receipt.replayable, receipt.classification
        assert receipt.graph_prefix_complete
        assert receipt.graph_prefix_compressed is not None
        with pytest.raises(ValueError, match="two representations"):
            DecisionAnswerReceiptArtifact.model_validate_json(
                receipt.model_copy(update={"graph_prefix": ()}).model_dump_json()
            )
        assert public.size_bytes <= 512 * 1024
        replay = await replay_decision_answer_receipt(
            artifact_store=artifacts,
            evidence_ref=public.artifact_ref,
            authorization_session_factory=sessions,
            isolated_session_factory=isolated_sessions,
            run_id=run_id,
            worktree_path=source,
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
        assert replay.original_status == "accepted"
        assert replay.rejection_phase is None
        projection = await GraphController(
            isolated_sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        ).read_projection(run_id)
        final_context = node_payload_view(projection, f"context-{len(titles) - 1}")
        assert final_context is not None
        assert final_context["title"] == titles[-1]
    finally:
        await engine.dispose()
        await isolated.dispose()


@pytest.mark.graph_qualification
async def test_pre_compression_receipt_retains_its_seal_and_authorized_replay(
    tmp_path: Path,
) -> None:
    artifacts, ref, source, sessions, isolated_sessions = await _capture(
        await _prepare(tmp_path / "prepared"),
        tmp_path / "capture",
        status="rejected",
        response="answer_validation: invalid disposition",
        authorize=False,
    )
    raw = json.loads(await artifacts.read(ref))
    raw.pop("graph_prefix_compressed")
    async with artifacts.publication():
        legacy_ref = await artifacts.put(
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode(),
            media_type=ref.media_type,
            encoding="utf-8",
        )
    receipt = DecisionAnswerReceiptArtifact.model_validate_json(json.dumps(raw))
    outcome = receipt.rejection_outcome
    assert outcome is not None
    owner = _decision_seed(receipt.run_id)[-1].model_copy(
        update={
            "event_id": "legacy-receipt-owner",
            "event_type": "decision_answer_rejected",
            "position": receipt.graph_position + 1,
            "payload": {
                "node_id": receipt.node_id,
                "execution_id": receipt.execution_id,
                "answer_attempt_id": receipt.answer_attempt_id,
                "delivery_id": receipt.delivery_id,
                "answer_sha256": outcome.submitted_answer_sha256,
                "failure_diagnostic": outcome.failure_diagnostic.model_copy(
                    update={"protected_evidence_refs": (f"artifact:{legacy_ref.content_hash}",)}
                ).model_dump(mode="json"),
                "decision_answer_receipt_ref": legacy_ref.model_dump(mode="json"),
            },
        }
    )
    async with sessions() as session:
        session.add(
            EventV2Model(
                aggregate_id=graph_aggregate_id(receipt.run_id),
                version=owner.position,
                event_type=owner.event_type,
                payload=owner.model_dump_json(),
                timestamp=owner.timestamp.isoformat(),
            )
        )
        await session.flush()
        await GraphEventStore(session).append_artifact_references(receipt.run_id, [owner])
        await session.commit()
    replay = await _replay(artifacts, legacy_ref, source, sessions, isolated_sessions)
    assert replay.replayed
    assert replay.original_status == "rejected"
