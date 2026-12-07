"""Permanent contracts for deterministic full, incremental, and checkpointed replay."""

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st
from pydantic import ValidationError

from orchestrator.graph import (
    Actor,
    ActorKind,
    GraphCommandContext,
    EventEnvelope,
    FakeClock,
    ExternalFileEntry,
    FileEntry,
    FileStateRecord,
    build_projection,
    apply_command,
    boundary_manifest_hash,
    execution_attempts_view,
    initial_projection,
    iter_final_invariant_blockers,
    project_graph_projection_snapshot,
    projection_from_checkpoint,
    projection_to_checkpoint,
    reduce_event,
    recovery_proof_hash,
    SequentialIdGenerator,
    task_states_view,
    task_region_snapshot_authority_view,
    task_verification_authority_view,
    candidate_producing_work_positions_view,
    node_payload_view,
    project_leases,
)
from orchestrator.graph_runtime import (
    CrashBarrierObservation,
    CrashBarrierRecoveryProof,
    CrashBarrierSlotState,
    schema_two_slot_lineage_authorized,
)
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.graph_projection_behavior_cases import behavior_cases, fold_events, replay_streams


STREAMS = replay_streams()


@pytest.mark.parametrize("case", behavior_cases(), ids=lambda case: case.event_type)
def test_matrix_streams_match_full_incremental_and_checkpoint_tail_replay_at_every_split(
    case,
) -> None:
    stream = case.stream
    full = fold_events(stream)
    full_query = case.query(full)
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        incremental = fold_events(stream[split:], prefix)
        assert incremental == full, (case.event_type, split)
        assert case.query(incremental) == full_query, (case.event_type, split, "incremental")

        checkpoint = projection_to_checkpoint(prefix)
        restored = projection_from_checkpoint(deepcopy(checkpoint))
        checkpoint_tail = fold_events(stream[split:], restored)
        assert checkpoint_tail == full, (case.event_type, split)
        assert case.query(checkpoint_tail) == full_query, (case.event_type, split, "checkpoint")


def test_gatekeeper_verdict_replay_after_checkpoint_preserves_projected_file_entry_type() -> None:
    stream = dict(STREAMS)["gatekeeper_verdict_recorded"]
    prefix = fold_events(stream[:3])
    full = fold_events(stream)

    restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))

    assert fold_events(stream[3:], restored) == full


def test_failed_correction_supersession_replays_identically_at_every_split() -> None:
    event = graph_event
    stream = [
        event(
            "node_created",
            {
                "node_id": "worker-original",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-original",
            },
            position=0,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "file-original",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-original",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-original",
                "task_region_id": "region-original",
            },
            position=1,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "candidate-original",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-original",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-original",
                "task_region_id": "region-original",
                "file_state_record_ids": ["file-original"],
                "value": {"summary": "original"},
            },
            position=2,
        ),
        event(
            "node_created",
            {
                "node_id": "verifier-original",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-original",
            },
            position=3,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "verification-original-failed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-original",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-original",
                "task_region_id": "region-original",
                "outcome": "failed",
                "value": {"outcome": "failed", "grades": []},
            },
            position=4,
        ),
        event(
            "verification_failed",
            {
                "node_id": "verifier-original",
                "verifier_node_id": "verifier-original",
                "candidate_id": "candidate-original",
                "task_region_id": "region-original",
                "record_id": "verification-original-failed",
                "outcome": "failed",
            },
            position=5,
        ),
        event(
            "node_created",
            {
                "node_id": "planner-gap-original",
                "kind": "gap_planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-original",
            },
            position=6,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "gap-original",
                "record_kind": "output",
                "record_type": "classified_gap",
                "producer_node_id": "planner-gap-original",
                "port": "classified_gap",
                "schema": "GapClassification",
                "value": {
                    "milestone_kind": "verification",
                    "classification": "corrective_work_required",
                    "source": "failed verification",
                    "task_region_id": "region-original",
                    "attempt_number": 1,
                },
            },
            position=7,
        ),
        event(
            "input_bound",
            {
                "edge_id": "edge-gap-correction",
                "to_node_id": "worker-correction",
                "to_port": "classified_gap",
                "record_ids": ["gap-original"],
                "bound_at_position": 7,
            },
            position=8,
        ),
        event(
            "node_created",
            {
                "node_id": "worker-correction",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-correction",
                "semantic_stage": "corrective_work",
            },
            position=9,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "file-correction",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-correction",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-correction",
                "task_region_id": "region-correction",
            },
            position=10,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "candidate-correction",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-correction",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-correction",
                "task_region_id": "region-correction",
                "file_state_record_ids": ["file-correction"],
                "supersedes_task_region_id": "region-original",
                "value": {"summary": "correction"},
            },
            position=11,
        ),
        event(
            "node_created",
            {
                "node_id": "verifier-correction",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-correction",
            },
            position=12,
        ),
        event(
            "output_record_accepted",
            {
                "record_id": "verification-correction-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-correction",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-correction",
                "task_region_id": "region-correction",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": []},
            },
            position=13,
        ),
        event(
            "verification_passed",
            {
                "node_id": "verifier-correction",
                "verifier_node_id": "verifier-correction",
                "candidate_id": "candidate-correction",
                "task_region_id": "region-correction",
                "record_id": "verification-correction-passed",
                "outcome": "passed",
            },
            position=14,
        ),
    ]
    full = build_projection(stream)
    expected_states = task_states_view(full)
    expected_blockers = list(iter_final_invariant_blockers(stream, full))
    assert expected_states == {
        "recovery-original": "accepted",
        "region-correction": "accepted",
        "region-original": "accepted",
    }
    assert expected_blockers == []

    for split in range(len(stream) + 1):
        prefix = build_projection(stream[:split])
        frozen_prefix = prefix.model_copy(deep=True)
        checkpoint = projection_to_checkpoint(prefix)
        frozen_checkpoint = deepcopy(checkpoint)
        restored = projection_from_checkpoint(deepcopy(checkpoint))
        replayed = _fold(restored, stream[split:])

        assert replayed == full, split
        assert task_states_view(replayed) == expected_states, split
        assert list(iter_final_invariant_blockers(stream, replayed)) == expected_blockers, split
        assert prefix == frozen_prefix, split
        assert checkpoint == frozen_checkpoint, split

    unrelated = graph_event(
        "node_created",
        {
            "node_id": "unrelated-recovery-work",
            "kind": "worker",
            "state": "planned",
            "task_region_id": "recovery-original",
        },
        position=15,
    )
    with_unrelated_member = reduce_event(full, unrelated)
    assert task_states_view(with_unrelated_member)["recovery-original"] == "pending"


def test_latest_check_result_controls_final_blocker_across_replay_modes() -> None:
    stream = [
        graph_event(
            "node_created",
            {"node_id": "check-node", "kind": "check", "state": "completed"},
            position=0,
        ),
        graph_event(
            "output_record_accepted",
            {
                "record_id": "check-failed",
                "record_type": "check_result",
                "producer_node_id": "check-node",
                "task_region_id": "region-1",
                "value": {
                    "status": "failed",
                    "classification": "environment_error",
                    "command_text": "uv run pytest",
                    "stderr_tail": "missing dependency",
                    "exit_code": 1,
                },
            },
            position=1,
        ),
        graph_event(
            "output_record_accepted",
            {
                "record_id": "check-passed",
                "record_type": "check_result",
                "producer_node_id": "check-node",
                "task_region_id": "region-1",
                "value": {
                    "status": "passed",
                    "classification": "passed",
                    "command_text": "uv run pytest",
                    "stderr_tail": "",
                    "exit_code": 0,
                },
            },
            position=2,
        ),
    ]
    full = build_projection(stream)
    expected = list(iter_final_invariant_blockers(stream, full))
    assert not [blocker for blocker in expected if blocker["kind"] == "failed_check_result"]

    assert list(iter_final_invariant_blockers(stream, full)) == expected
    assert list(iter_final_invariant_blockers([], full)) == expected

    for split in range(len(stream) + 1):
        prefix = build_projection(stream[:split])
        restored = projection_from_checkpoint(
            deepcopy(projection_to_checkpoint(prefix)),
        )
        replayed = _fold(restored, stream[split:])
        assert list(iter_final_invariant_blockers(stream, replayed)) == expected, split
        assert list(iter_final_invariant_blockers(stream[split:], replayed)) == expected, split


def test_failed_node_reason_survives_projection_only_and_checkpoint_replay() -> None:
    stream = [
        graph_event(
            "node_created",
            {"node_id": "worker-failed", "kind": "worker", "state": "running"},
            position=0,
        ),
        graph_event(
            "agent_died",
            {
                "lease_id": "lease-1",
                "node_id": "worker-failed",
                "reason": "runner exited with status 17",
            },
            position=1,
        ),
        graph_event(
            "node_state_changed",
            {
                "node_id": "worker-failed",
                "new_state": "failed",
            },
            position=2,
        ),
    ]
    full = build_projection(stream)
    expected = {"worker-failed": "runner exited with status 17"}
    assert (
        project_graph_projection_snapshot(stream, projection=full).failed_node_reasons == expected
    )
    assert project_graph_projection_snapshot([], projection=full).failed_node_reasons == expected

    for split in range(len(stream) + 1):
        prefix = build_projection(stream[:split])
        restored = projection_from_checkpoint(
            deepcopy(projection_to_checkpoint(prefix)),
        )
        replayed = _fold(restored, stream[split:])
        assert (
            project_graph_projection_snapshot([], projection=replayed).failed_node_reasons
            == expected
        ), split


def test_check_environment_failure_reason_matches_history_and_projection_views() -> None:
    stream = [
        graph_event(
            "node_created",
            {"node_id": "check-node", "kind": "check", "state": "completed"},
            position=0,
        ),
        graph_event(
            "output_record_accepted",
            {
                "record_id": "check-tool-unavailable",
                "record_type": "check_result",
                "producer_node_id": "check-node",
                "task_region_id": "region-1",
                "value": {
                    "status": "failed",
                    "classification": "tool_unavailable",
                    "command_text": "orchestrator check run",
                    "stderr_tail": "provider detail",
                    "exit_code": None,
                },
            },
            position=1,
        ),
    ]
    full = build_projection(stream)
    expected = [
        blocker
        for blocker in iter_final_invariant_blockers(stream, full)
        if blocker["kind"] == "failed_check_result"
    ]
    assert expected[0]["reason"] == "check tool unavailable while running: orchestrator check run"

    assert [
        blocker
        for blocker in iter_final_invariant_blockers([], full)
        if blocker["kind"] == "failed_check_result"
    ] == expected
    for split in range(len(stream) + 1):
        prefix = build_projection(stream[:split])
        restored = projection_from_checkpoint(
            deepcopy(projection_to_checkpoint(prefix)),
        )
        replayed = _fold(restored, stream[split:])
        assert [
            blocker
            for blocker in iter_final_invariant_blockers(stream[split:], replayed)
            if blocker["kind"] == "failed_check_result"
        ] == expected, split


def test_canonical_gatekeeper_stream_preserves_ordinary_and_external_entry_subtypes() -> None:
    stream = dict(STREAMS)["gatekeeper_verdict_recorded"]
    direct = fold_events(stream)
    direct_record = direct.records.by_id["file-state-1"]
    assert isinstance(direct_record, FileStateRecord)
    assert type(direct_record.untracked[0]) is FileEntry
    assert type(direct_record.external[0]) is ExternalFileEntry

    restored = projection_from_checkpoint(
        deepcopy(projection_to_checkpoint(fold_events(stream[:3])))
    )
    replayed = fold_events(stream[3:], restored)
    replayed_record = replayed.records.by_id["file-state-1"]
    assert isinstance(replayed_record, FileStateRecord)
    assert type(replayed_record.untracked[0]) is FileEntry
    assert type(replayed_record.external[0]) is ExternalFileEntry


def _fold(projection: Any, events: tuple[EventEnvelope, ...] | list[EventEnvelope]) -> Any:
    for event in events:
        projection = reduce_event(projection, event)
    return projection


def test_retired_node_stale_callback_stream_matches_at_every_replay_split() -> None:
    events = (
        EventEnvelope(
            event_id="created",
            run_id="retired-run",
            position=0,
            event_type="node_created",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=FakeClock().now(),
            payload={"node_id": "retired-worker", "kind": "worker", "state": "planned"},
        ),
        EventEnvelope(
            event_id="retired",
            run_id="retired-run",
            position=1,
            event_type="node_state_changed",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=FakeClock().now(),
            payload={"node_id": "retired-worker", "new_state": "retired"},
        ),
        EventEnvelope(
            event_id="stale-callback",
            run_id="retired-run",
            position=2,
            event_type="callback_rejected_stale",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=FakeClock().now(),
            payload={
                "node_id": "retired-worker",
                "lease_id": "lease-retired",
                "lease_generation": 1,
                "execution_id": "execution-retired",
                "idempotency_key": "retired-callback",
                "payload": None,
                "reason": "node_retired",
            },
        ),
    )
    full = build_projection(list(events))

    for split in range(len(events) + 1):
        prefix = build_projection(list(events[:split]))
        assert _fold(prefix, events[split:]) == full
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        assert _fold(restored, events[split:]) == full


def test_recovered_retry_lineage_survives_every_checkpoint_split() -> None:
    """Schema-2 lineage remains authoritative after any checkpoint boundary."""
    clock = FakeClock()
    tree_sha = "a" * 40
    boundary_hash = boundary_manifest_hash(tree_sha, [])
    proof_hash = recovery_proof_hash(
        execution_id="execution-1",
        recovery_id="recovery-1",
        node_id="effectful-1",
        lease_id="lease-1",
        lease_generation=1,
        baseline_snapshot_id="baseline-1",
        baseline_tree_sha=tree_sha,
        requested_paths=(),
        restored_paths=(),
        removed_paths=(),
    )

    def event(position: int, event_type: str, payload: dict[str, object]) -> EventEnvelope:
        return EventEnvelope(
            event_id=f"lineage-{position}",
            run_id="lineage-run",
            position=position,
            event_type=event_type,
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=clock.now(),
            payload=payload,
        )

    stream = (
        event(
            0,
            "node_created",
            {
                "node_id": "effectful-1",
                "kind": "worker",
                "state": "running",
                "attempt_number": 1,
                "max_attempts": 3,
            },
        ),
        event(
            1,
            "lease_granted",
            {
                "lease_id": "lease-1",
                "node_id": "effectful-1",
                "generation": 1,
                "execution_id": "execution-1",
                "base_snapshot_id": "base-1",
            },
        ),
        event(
            2,
            "runner_baseline_recorded",
            {
                "execution_id": "execution-1",
                "node_id": "effectful-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "lease_base_snapshot_id": "base-1",
                "baseline_snapshot_id": "baseline-1",
                "baseline_tree_sha": tree_sha,
                "entries": [],
                "boundary_hash": boundary_hash,
            },
        ),
        event(
            3,
            "runner_submission_staged",
            {
                "execution_id": "execution-1",
                "node_id": "effectful-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "idempotency_key": "staged-1",
                "payload": {},
                "payload_hash": "sha256:" + "b" * 64,
                "staged_snapshot_id": "staged-1",
                "staged_tree_sha": tree_sha,
                "boundary_hash": boundary_hash,
                "boundary_entries": [],
                "base_snapshot_id": "base-1",
                "observed_graph_position": 1,
                "is_mutating": True,
                "complete_node": True,
                "new_state": "completed",
            },
        ),
        event(
            4,
            "runner_recovery_requested",
            {
                "execution_id": "execution-1",
                "recovery_id": "recovery-1",
                "node_id": "effectful-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "reason": "runner_died",
                "max_attempts": 3,
                "retry_after_recovery": True,
                "baseline_snapshot_id": "baseline-1",
                "baseline_tree_sha": tree_sha,
                "final_tree_sha": tree_sha,
                "final_boundary_hash": boundary_hash,
                "final_boundary_entries": [],
                "paths": [],
            },
        ),
        event(
            5,
            "runner_recovery_completed",
            {
                "execution_id": "execution-1",
                "recovery_id": "recovery-1",
                "node_id": "effectful-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "baseline_snapshot_id": "baseline-1",
                "baseline_tree_sha": tree_sha,
                "requested_paths": [],
                "proof_hash": proof_hash,
                "restored_paths": [],
                "removed_paths": [],
                "disposition": "restored_unwitnessed",
            },
        ),
        event(
            6,
            "runtime_retry_scheduled",
            {
                "node_id": "effectful-1",
                "lease_id": "lease-1",
                "generation": 1,
                "policy": "immediate",
                "reason": "runner_died",
            },
        ),
    )
    first_slot = CrashBarrierSlotState(
        slot=1,
        point="after_staging_pre_witness",
        status="consumed_after_process_loss",
        node_id="effectful-1",
        execution_id="execution-1",
        lease_id="lease-1",
        lease_generation=1,
        owner_pid=1234,
        owner_create_time=1.0,
        release_token="f" * 48,
        reached_at=clock.now(),
    )

    for split in range(len(stream) + 1):
        prefix = build_projection(list(stream[:split]))
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        replayed = _fold(restored, stream[split:])
        attempt = execution_attempts_view(replayed)["execution-1"]
        assert attempt.state == "recovered", split
        assert attempt.completion_disposition == "restored_unwitnessed", split
        assert attempt.retry_scheduled is True, split
        proof = CrashBarrierRecoveryProof(
            node_id=attempt.node_id,
            execution_id=attempt.execution_id,
            lease_generation=attempt.lease_generation,
            state="recovered",
            completion_disposition=attempt.completion_disposition,
            retry_authorized=attempt.retry_scheduled,
        )
        valid = CrashBarrierObservation(
            run_id="lineage-run",
            node_id="effectful-1",
            execution_id="execution-2",
            lease_id="lease-2",
            lease_generation=2,
            node_kind="worker",
            node_role="builder",
            semantic_stage="effectful_batch",
            point="after_witness_pre_finalization",
            attempt_state="completion_witnessed",
            recovered_attempts=(proof,),
        )
        assert schema_two_slot_lineage_authorized(first_slot, valid) is True, split
        assert (
            schema_two_slot_lineage_authorized(
                first_slot, valid.model_copy(update={"lease_generation": 1})
            )
            is False
        ), split
        assert (
            schema_two_slot_lineage_authorized(
                first_slot, valid.model_copy(update={"execution_id": "execution-1"})
            )
            is False
        ), split


def test_copied_legacy_incident_staged_stream_replays_and_recovers_fail_closed() -> None:
    fixture_path = Path(__file__).parents[1] / "fixtures" / "graph" / "legacy-staged-incident.json"
    raw_events = json.loads(fixture_path.read_text(encoding="utf-8"))
    stream = tuple(EventEnvelope.model_validate(item) for item in raw_events)
    full = build_projection(list(stream))
    execution_id = "exec-ab62d27ce1284035a451143db5a27692"
    full_attempt = execution_attempts_view(full)[execution_id]
    assert full_attempt.state == "submission_staged"
    assert full_attempt.completion_disposition == "durably_staged"
    assert full_attempt.runner_return_kind is None

    for split in range(len(stream) + 1):
        prefix = build_projection(list(stream[:split]))
        assert _fold(prefix, stream[split:]) == full
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        assert _fold(restored, stream[split:]) == full

    recovery = apply_command(
        full,
        list(stream),
        "request_runner_recovery",
        {
            "execution_id": execution_id,
            "node_id": "worker-reliable-plan-rp-01",
            "lease_id": "lease-8fd4e1385a904de5acd2c3d062269f2f",
            "lease_generation": 1,
            "reason": "runner_died",
            "error_detail": "legacy staged attempt has no durable completion witness",
            "max_attempts": 1,
            "final_tree_sha": "95b9aa9671492c11c80eecb7fca46d8456dcfab4",
            "boundary_hash": (
                "sha256:48b68511f3ee8a1b22e40d2c76caee586c985b6563c795ca1617c6c76418609d"
            ),
            "boundary_entries": [],
        },
        GraphCommandContext(
            run_id="917a81b5-117c-403b-b344-640696e8d750",
            current_graph_position=146,
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert [item.event_type for item in recovery] == ["runner_recovery_requested"]
    requested = reduce_event(full, recovery[0])
    attempt = execution_attempts_view(requested)[execution_id]
    proof = recovery_proof_hash(
        execution_id=execution_id,
        recovery_id=str(attempt.recovery_id),
        node_id=attempt.node_id,
        lease_id=attempt.lease_id,
        lease_generation=attempt.lease_generation,
        baseline_snapshot_id=str(attempt.baseline_snapshot_id),
        baseline_tree_sha=str(attempt.baseline_tree_sha),
        requested_paths=(),
        restored_paths=(),
        removed_paths=(),
    )
    completed = apply_command(
        requested,
        [*stream, recovery[0]],
        "complete_runner_recovery",
        {
            "execution_id": execution_id,
            "recovery_id": attempt.recovery_id,
            "node_id": attempt.node_id,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "baseline_snapshot_id": attempt.baseline_snapshot_id,
            "baseline_tree_sha": attempt.baseline_tree_sha,
            "requested_paths": [],
            "restored_paths": [],
            "removed_paths": [],
            "proof_hash": proof,
        },
        GraphCommandContext(
            run_id="917a81b5-117c-403b-b344-640696e8d750",
            current_graph_position=147,
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert completed[0].event_type == "runner_recovery_completed"
    assert completed[0].payload["disposition"] == "restored_unwitnessed"
    assert not any(
        item.event_type in {"runner_execution_finalized", "callback_accepted"}
        for item in (*recovery, *completed)
    )


def test_invalid_checkpoint_fails_strictly_without_sibling_salvage() -> None:
    raw = projection_to_checkpoint(initial_projection())
    raw["lifecycle"] = {"unknown": True}

    with pytest.raises(ValidationError):
        projection_from_checkpoint(raw)


@st.composite
def valid_bounded_event_sequences(draw: st.DrawFn) -> list[EventEnvelope]:
    ready_flags = draw(st.lists(st.booleans(), min_size=0, max_size=5))
    events: list[EventEnvelope] = []
    position = 0
    if draw(st.booleans()):
        events.append(
            EventEnvelope(
                event_id=f"generated-{position}",
                run_id="generated-run",
                position=position,
                event_type="run_lifecycle_changed",
                schema_version=1,
                actor=Actor(kind=ActorKind.CONTROLLER),
                timestamp=FakeClock().now(),
                payload={
                    "command_type": "start",
                    "from_state": "queued",
                    "to_state": "active",
                    "trigger": "hypothesis",
                },
            )
        )
        position += 1
    for index, becomes_ready in enumerate(ready_flags):
        node_id = f"generated-node-{index}"
        events.append(
            EventEnvelope(
                event_id=f"generated-{position}",
                run_id="generated-run",
                position=position,
                event_type="node_created",
                schema_version=1,
                actor=Actor(kind=ActorKind.CONTROLLER),
                timestamp=FakeClock().now(),
                payload={"node_id": node_id, "kind": "worker", "state": "planned"},
            )
        )
        position += 1
        if becomes_ready:
            events.append(
                EventEnvelope(
                    event_id=f"generated-{position}",
                    run_id="generated-run",
                    position=position,
                    event_type="node_state_changed",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=FakeClock().now(),
                    payload={
                        "node_id": node_id,
                        "new_state": "ready",
                        "trigger": "hypothesis",
                    },
                )
            )
            position += 1
    return events


@given(valid_bounded_event_sequences())
@settings(max_examples=20, deadline=None)
def test_generated_valid_event_sequences_have_equivalent_replay_paths(
    events: list[EventEnvelope],
) -> None:
    stream = tuple(events)
    full = build_projection(list(stream))
    for split in range(len(stream) + 1):
        prefix = build_projection(list(stream[:split]))
        assert _fold(prefix, stream[split:]) == full

        checkpoint = projection_to_checkpoint(prefix)
        restored = projection_from_checkpoint(deepcopy(checkpoint))
        assert _fold(restored, stream[split:]) == full


@pytest.mark.parametrize("late_kind", ["candidate", "fan_out_inputs"])
def test_late_output_retains_exact_old_lease_incarnation_at_every_split(late_kind: str) -> None:
    def record(
        record_id: str, lease_id: str, execution_id: str, generation: int, kind: str
    ) -> dict[str, object]:
        return {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": kind,
            "producer_node_id": "worker",
            "port": "candidate" if kind == "candidate" else "reader_output",
            "schema": "ImplementationCandidate" if kind == "candidate" else "FanOutInputs",
            "candidate_id": record_id,
            "task_region_id": "region",
            "attempt_number": 1,
            "value": {"summary": record_id},
            "provenance": {
                "producer_lease_id": lease_id,
                "producer_execution_id": execution_id,
                "producer_lease_generation": generation,
            },
        }

    stream = [
        graph_event(
            "node_created",
            {
                "node_id": "worker",
                "state": "running",
                "attempt_number": 1,
                "task_region_id": "region",
            },
            position=0,
        ),
        graph_event(
            "lease_granted",
            {
                "lease_id": "old-lease",
                "node_id": "worker",
                "execution_id": "old-execution",
                "generation": 1,
                "expires_at": "2026-01-01T00:05:00Z",
            },
            position=1,
        ),
        graph_event(
            "lease_granted",
            {
                "lease_id": "new-lease",
                "node_id": "worker",
                "execution_id": "new-execution",
                "generation": 2,
                "expires_at": "2026-01-01T00:05:00Z",
            },
            position=2,
        ),
        graph_event(
            "output_record_accepted",
            record("current", "new-lease", "new-execution", 2, "candidate"),
            position=3,
        ),
        graph_event(
            "output_record_accepted",
            record("late-old", "old-lease", "old-execution", 1, late_kind),
            position=4,
        ),
    ]
    full = fold_events(stream)
    assert task_verification_authority_view(full)["region"].candidate_id == "current"
    assert candidate_producing_work_positions_view(full) == {"current": 2, "late-old": 1}
    before_late = fold_events(stream[:-1])
    incremental_late = reduce_event(before_late, stream[-1])
    assert incremental_late.nodes is before_late.nodes
    assert incremental_late.execution is before_late.execution
    assert incremental_late.governance is before_late.governance
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        for rebuilt in [fold_events(stream[split:], prefix), fold_events(stream[split:], restored)]:
            assert rebuilt == full
            assert task_verification_authority_view(rebuilt) == task_verification_authority_view(
                full
            )
            assert candidate_producing_work_positions_view(rebuilt) == {"current": 2, "late-old": 1}


def test_old_schema24_checkpoint_is_rejected_for_causal_provenance() -> None:
    checkpoint = deepcopy(projection_to_checkpoint(initial_projection()))
    checkpoint["schema_version"] = 24
    with pytest.raises(ValueError, match="unsupported projection checkpoint schema 24"):
        projection_from_checkpoint(checkpoint)


@pytest.mark.parametrize("reused", [False, True])
def test_unbound_same_attempt_historical_candidate_requires_unique_work_incarnation(
    reused: bool,
) -> None:
    stream = [
        graph_event(
            "node_created",
            {
                "node_id": "historical",
                "state": "running",
                "attempt_number": 1,
                "task_region_id": "region",
            },
            position=1,
        )
    ]
    if reused:
        stream.extend(
            [
                graph_event(
                    "node_state_changed",
                    {"node_id": "historical", "new_state": "ready", "attempt_number": 1},
                    position=2,
                ),
                graph_event(
                    "node_state_changed",
                    {"node_id": "historical", "new_state": "running", "attempt_number": 1},
                    position=3,
                ),
            ]
        )
    stream.append(
        graph_event(
            "output_record_accepted",
            {
                "record_id": "unbound",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "historical",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "unbound",
                "task_region_id": "region",
                "attempt_number": 1,
                "value": {"summary": "historical output without execution identity"},
            },
            position=4,
        )
    )
    full = fold_events(stream)
    authority = task_verification_authority_view(full)["region"]
    assert authority.ambiguous is reused
    assert authority.candidate_id == (None if reused else "unbound")
    assert candidate_producing_work_positions_view(full)["unbound"] == (None if reused else 1)
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        assert fold_events(stream[split:], prefix) == full
        assert fold_events(stream[split:], restored) == full


def test_new_proven_same_candidate_incarnation_replaces_prior_owner() -> None:
    stream = [
        graph_event(
            "node_created",
            {
                "node_id": "worker",
                "state": "running",
                "attempt_number": 1,
                "task_region_id": "region",
            },
            position=0,
        ),
        graph_event(
            "lease_granted",
            {
                "lease_id": "lease1",
                "node_id": "worker",
                "execution_id": "execution1",
                "generation": 1,
                "expires_at": "2026-01-01T00:05:00Z",
            },
            position=1,
        ),
    ]

    def output(
        record_id: str, lease: str, execution: str, generation: int, position: int
    ) -> EventEnvelope:
        return graph_event(
            "output_record_accepted",
            {
                "record_id": record_id,
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "shared",
                "task_region_id": "region",
                "attempt_number": 1,
                "value": {"summary": record_id},
                "provenance": {
                    "producer_lease_id": lease,
                    "producer_execution_id": execution,
                    "producer_lease_generation": generation,
                },
            },
            position=position,
        )

    stream.extend(
        [
            output("first-record", "lease1", "execution1", 1, 2),
            graph_event(
                "lease_granted",
                {
                    "lease_id": "lease2",
                    "node_id": "worker",
                    "execution_id": "execution2",
                    "generation": 2,
                    "expires_at": "2026-01-01T00:05:00Z",
                },
                position=3,
            ),
            output("second-record", "lease2", "execution2", 2, 4),
            output("late-first-record", "lease1", "execution1", 1, 5),
        ]
    )
    full = fold_events(stream)
    authority = task_verification_authority_view(full)["region"]
    assert (authority.candidate_record_id, authority.candidate_work_position) == (
        "second-record",
        3,
    )
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        assert fold_events(stream[split:], prefix) == full
        assert fold_events(stream[split:], restored) == full


def _exact_record_verification_stream() -> list[EventEnvelope]:
    def candidate(record_id: str, producer: str) -> dict[str, object]:
        return {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": "candidate",
            "producer_node_id": producer,
            "port": "candidate",
            "schema": "ImplementationCandidate",
            "candidate_id": "shared",
            "task_region_id": "region",
            "attempt_number": 1,
            "value": {"summary": record_id},
        }

    def report(record_id: str, producer: str, candidate_id: str, outcome: str) -> dict[str, object]:
        return {
            "record_id": record_id,
            "record_kind": "verification",
            "record_type": "verification_report",
            "producer_node_id": producer,
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": candidate_id,
            "task_region_id": "region",
            "outcome": outcome,
            "value": {"outcome": outcome, "grades": []},
        }

    def verdict(
        record_id: str, producer: str, candidate_id: str, outcome: str
    ) -> dict[str, object]:
        return {
            "verifier_node_id": producer,
            "record_id": record_id,
            "candidate_id": candidate_id,
            "task_region_id": "region",
            "value": {"outcome": outcome},
        }

    data = [
        (
            "node_created",
            {
                "node_id": "old-worker",
                "state": "running",
                "task_region_id": "region",
                "attempt_number": 1,
            },
        ),
        ("output_record_accepted", candidate("old-record", "old-worker")),
        (
            "node_created",
            {
                "node_id": "old-verifier",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "region",
                "attempt_number": 9,
            },
        ),
        ("output_record_accepted", report("old-report", "old-verifier", "shared", "passed")),
        ("verification_passed", verdict("old-report", "old-verifier", "shared", "passed")),
        (
            "node_created",
            {
                "node_id": "new-worker",
                "state": "running",
                "task_region_id": "region",
                "attempt_number": 1,
            },
        ),
        ("output_record_accepted", candidate("new-record", "new-worker")),
        ("output_record_accepted", report("late-old-report", "old-verifier", "shared", "passed")),
        ("verification_passed", verdict("late-old-report", "old-verifier", "shared", "passed")),
        (
            "node_created",
            {
                "node_id": "new-verifier",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "region",
                "attempt_number": 1,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "current-edge",
                "from_node_id": "new-worker",
                "from_port": "candidate",
                "to_node_id": "new-verifier",
                "to_port": "candidate_under_test",
                "edge_type": "data",
                "binding_mode": "all",
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "current-edge",
                "to_node_id": "new-verifier",
                "to_port": "candidate_under_test",
                "record_ids": ["new-record"],
                "bound_at_position": 0,
            },
        ),
        (
            "output_record_accepted",
            report("current-report", "new-verifier", "new-record", "failed"),
        ),
        ("verification_failed", verdict("current-report", "new-verifier", "new-record", "failed")),
    ]
    stream = [graph_event(kind, payload, position=i) for i, (kind, payload) in enumerate(data)]
    return stream


def test_exact_record_verification_ownership_survives_reused_logical_id_at_every_split() -> None:
    stream = _exact_record_verification_stream()
    after_old = fold_events(stream[:5])
    assert task_verification_authority_view(after_old)["region"].report_id == "old-report"
    after_new = fold_events(stream[:9])
    authority = task_verification_authority_view(after_new)["region"]
    assert (authority.candidate_record_id, authority.report_id, authority.node_id) == (
        "new-record",
        None,
        None,
    )
    assert authority.ambiguous is False
    full = fold_events(stream)
    authority = task_verification_authority_view(full)["region"]
    assert (authority.candidate_record_id, authority.report_id, authority.node_id) == (
        "new-record",
        "current-report",
        "new-verifier",
    )
    assert task_states_view(full)["region"] == "needs_revision"
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        for rebuilt in [fold_events(stream[split:], prefix), fold_events(stream[split:], restored)]:
            assert rebuilt == full
            assert task_verification_authority_view(rebuilt) == task_verification_authority_view(
                full
            )
            assert task_states_view(rebuilt)["region"] == "needs_revision"


@pytest.mark.graph_qualification
def test_snapshot_authority_binds_the_exact_candidate_record_when_logical_id_is_reused() -> None:
    """A late old verdict cannot accept a new candidate sharing its logical ID."""
    stream: list[EventEnvelope] = []
    after_late_old = 0
    for source in _exact_record_verification_stream():
        payload = deepcopy(source.payload)
        record_id = payload.get("record_id")
        if source.event_type == "output_record_accepted" and record_id in {
            "old-record",
            "new-record",
        }:
            name = "old" if record_id == "old-record" else "new"
            file_id = f"{name}-file"
            stream.append(
                graph_event(
                    "file_state_accepted",
                    {
                        "record_id": file_id,
                        "record_kind": "file_state",
                        "record_type": "file_state",
                        "producer_node_id": f"{name}-worker",
                        "candidate_id": "shared",
                        "task_region_id": "region",
                        "snapshot_id": f"{name}-snapshot",
                        "base_snapshot_id": "baseline",
                        "verdict": "captured",
                        "paths": [],
                    },
                    position=len(stream),
                )
            )
            payload["file_state_record_ids"] = [file_id]
            payload["value"]["file_state_record_ids"] = [file_id]
        if source.event_type == "output_record_accepted" and record_id == "late-old-report":
            stream.append(
                graph_event(
                    "edge_created",
                    {
                        "edge_id": "old-candidate-to-verifier",
                        "from_node_id": "old-worker",
                        "from_port": "candidate",
                        "to_node_id": "old-verifier",
                        "to_port": "candidate_under_test",
                        "edge_type": "data",
                        "binding_mode": "all",
                    },
                    position=len(stream),
                )
            )
            stream.append(
                graph_event(
                    "input_bound",
                    {
                        "edge_id": "old-candidate-to-verifier",
                        "to_node_id": "old-verifier",
                        "to_port": "candidate_under_test",
                        "record_ids": ["old-record"],
                        "bound_at_position": len(stream),
                    },
                    position=len(stream),
                )
            )
        stream.append(graph_event(source.event_type, payload, position=len(stream)))
        if source.event_type == "verification_passed" and record_id == "late-old-report":
            after_late_old = len(stream)

    assert after_late_old
    waiting_projection = fold_events(stream[:after_late_old])
    waiting = task_region_snapshot_authority_view(waiting_projection)["region"]
    assert waiting.accepted_snapshot is None
    assert waiting.current_candidate_snapshot is not None
    assert waiting.current_candidate_snapshot.snapshot_id == "new-snapshot"
    assert waiting.current_candidate_snapshot.verification_outcome is None
    full = fold_events(stream)
    authority = task_region_snapshot_authority_view(full)["region"]
    assert authority.accepted_snapshot is None
    assert authority.current_candidate_snapshot is not None
    assert authority.current_candidate_snapshot.snapshot_id == "new-snapshot"
    assert authority.current_candidate_snapshot.verification_record_id == "current-report"
    assert authority.current_candidate_snapshot.verification_outcome == "failed"
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        assert task_region_snapshot_authority_view(fold_events(stream[split:], restored)) == (
            task_region_snapshot_authority_view(full)
        )


@pytest.mark.parametrize("missing_field", ["candidate_record_id", "position"])
def test_missing_current_semantic_report_fact_is_explicitly_ambiguous(missing_field: str) -> None:
    full = fold_events(_exact_record_verification_stream())
    serialized = projection_to_checkpoint(full)["state"]
    serialized["verification"]["failed_results_by_record_id"]["current-report"].pop(missing_field)
    missing = type(full).model_validate(serialized)
    authority = task_verification_authority_view(missing)["region"]
    assert authority.ambiguous is True
    assert authority.report_id is None
    assert authority.node_id is None


@pytest.mark.parametrize(
    "field,value", [("candidate_record_id", 3), ("position", "later"), ("position", -2)]
)
def test_malformed_current_semantic_report_fact_rejects_public_projection(
    field: str, value: object
) -> None:
    full = fold_events(_exact_record_verification_stream())
    serialized = projection_to_checkpoint(full)["state"]
    serialized["verification"]["failed_results_by_record_id"]["current-report"][field] = value
    with pytest.raises(ValidationError):
        type(full).model_validate(serialized)


@pytest.mark.parametrize("event_kind", ["node_created", "node_state_changed", "lease_granted"])
def test_prospective_events_do_not_invent_negative_work_provenance(event_kind: str) -> None:
    prefix = fold_events(
        [
            graph_event(
                "node_created",
                {"node_id": "worker", "state": "planned", "task_region_id": "region"},
                position=0,
            )
        ]
    )
    payloads = {
        "node_created": {"node_id": "new-worker", "state": "running", "task_region_id": "region"},
        "node_state_changed": {"node_id": "worker", "new_state": "running"},
        "lease_granted": {
            "node_id": "worker",
            "lease_id": "draft-lease",
            "generation": 1,
            "execution_id": "draft-execution",
            "expires_at": "2026-01-01T00:05:00Z",
        },
    }
    draft = reduce_event(prefix, graph_event(event_kind, payloads[event_kind], position=-1))
    serialized = projection_to_checkpoint(draft)["state"]
    node_id = "new-worker" if event_kind == "node_created" else "worker"
    assert serialized["nodes"][node_id].get("runtime", {}).get("work_started_position") is None
    if event_kind == "lease_granted":
        assert serialized["execution"]["leases"]["draft-lease"].get("grant_position") is None


def test_public_node_and_lease_adapters_do_not_expose_internal_work_facts() -> None:
    full = fold_events(
        [
            graph_event(
                "node_created",
                {"node_id": "worker", "state": "running", "task_region_id": "region"},
                position=0,
            ),
            graph_event(
                "lease_granted",
                {
                    "node_id": "worker",
                    "lease_id": "lease1",
                    "generation": 1,
                    "execution_id": "execution1",
                    "expires_at": "2026-01-01T00:05:00Z",
                },
                position=1,
            ),
            graph_event(
                "lease_granted",
                {
                    "node_id": "worker",
                    "lease_id": "lease2",
                    "generation": 2,
                    "execution_id": "execution2",
                    "expires_at": "2026-01-01T00:05:00Z",
                },
                position=2,
            ),
        ]
    )
    state = projection_to_checkpoint(full)["state"]
    assert state["nodes"]["worker"]["runtime"]["work_started_position"] == 2
    assert state["nodes"]["worker"]["runtime"]["previous_work_position"] == 1
    payload = node_payload_view(full, "worker")
    assert payload is not None
    assert "work_started_position" not in payload
    assert "previous_work_position" not in payload
    assert all(
        "grant_position" not in lease for lease in project_leases([], projection=full).values()
    )


def test_literal_historical_verification_survives_precreated_node_order_at_every_split() -> None:
    data = [
        (
            "node_created",
            {
                "node_id": "verifier",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region",
            },
        ),
        (
            "node_created",
            {
                "node_id": "worker",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region",
            },
        ),
        (
            "output_record_accepted",
            {
                "record_id": "candidate",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker",
                "candidate_id": "candidate",
                "task_region_id": "region",
                "attempt_number": 1,
                "value": {"summary": "retained historical work"},
            },
        ),
        (
            "output_record_accepted",
            {
                "record_id": "report",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier",
                "candidate_id": "candidate",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": []},
            },
        ),
        (
            "verification_passed",
            {
                "verifier_node_id": "verifier",
                "candidate_id": "candidate",
                "record_id": "report",
                "task_region_id": "region",
                "value": {"outcome": "passed"},
            },
        ),
        (
            "file_state_accepted",
            {
                "record_id": "file",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker",
                "candidate_id": "candidate",
                "task_region_id": "region",
                "snapshot_id": "snapshot",
                "base_snapshot_id": "base",
                "verdict": "captured",
                "paths": [],
            },
        ),
    ]
    stream = [graph_event(kind, payload, position=i) for i, (kind, payload) in enumerate(data)]
    full = fold_events(stream)
    assert task_states_view(full)["region"] == "accepted"
    assert task_verification_authority_view(full)["region"].report_id == "report"
    for split in range(len(stream) + 1):
        prefix = fold_events(stream[:split])
        restored = projection_from_checkpoint(deepcopy(projection_to_checkpoint(prefix)))
        for rebuilt in [fold_events(stream[split:], prefix), fold_events(stream[split:], restored)]:
            assert rebuilt == full
            assert task_states_view(rebuilt)["region"] == "accepted"
