"""Large runner boundary manifests are recorded once and referenced (defect 3).

Inline, a manifest above roughly 150 paths pushed its boundary event past the
32 KiB envelope limit, so the builder could neither submit nor recover.
"""

from __future__ import annotations

from typing import Any

import pytest

from orchestrator.graph import (
    MAX_EVENT_ENVELOPE_BYTES,
    EventEnvelope,
    ProjectionReplayConflictError,
    boundary_manifest_hash,
    boundary_manifest_hashes_view,
    derive_recovery_paths,
    execution_attempts_view,
    projection_from_checkpoint,
    projection_to_checkpoint,
    reduce_event,
    thaw_json,
)

from tests.unit.test_graph_runner_boundary_commands import (
    HASH,
    OID,
    _apply,
    _entry,
    _projection,
    _witness_payload,
)

CHANGED = "sha256:" + "c" * 64


def _entries(count: int, *, prefix: str = "big/file", fingerprint: str = HASH) -> list[Any]:
    return [
        _entry(f"{prefix}-{index:04d}.txt", kind="untracked", fingerprint=fingerprint)
        for index in range(count)
    ]


def _baseline(projection: Any, entries: list[Any]) -> list[EventEnvelope]:
    return _apply(
        projection,
        "record_runner_baseline",
        {
            "execution_id": "exec",
            "node_id": "node",
            "lease_id": "lease",
            "lease_generation": 1,
            "baseline_snapshot_id": "snap",
            "baseline_tree_sha": OID,
            "entries": entries,
            "cache_roots": [],
        },
    )


def _stage(projection: Any, entries: list[Any]) -> list[EventEnvelope]:
    return _apply(
        projection,
        "stage_runner_submission",
        {
            "execution_id": "exec",
            "node_id": "node",
            "lease_id": "lease",
            "lease_generation": 1,
            "base_snapshot_id": "snap",
            "observed_graph_position": 2,
            "idempotency_key": "key",
            "payload": {},
            "is_mutating": False,
            "complete_node": False,
            "new_state": "completed",
            "staged_snapshot_id": "staged",
            "staged_tree_sha": OID,
            "boundary_hash": HASH,
            "boundary_entries": entries,
        },
    )


def _reduce(projection: Any, events: list[EventEnvelope]) -> Any:
    for event in events:
        projection = reduce_event(projection, event)
    return projection


def _envelope_bytes(event: EventEnvelope) -> int:
    return len(event.model_dump_json().encode("utf-8"))


def test_a_400_path_manifest_fits_the_envelope_and_is_recorded_once() -> None:
    projection = _projection()
    entries = _entries(400)

    baseline = _baseline(projection, entries)

    chunks = [
        event for event in baseline if event.event_type == "runner_boundary_manifest_recorded"
    ]
    recorded = baseline[-1]
    assert len(chunks) > 1
    assert [event.event_type for event in baseline] == [
        *["runner_boundary_manifest_recorded"] * len(chunks),
        "runner_baseline_recorded",
    ]
    assert all(_envelope_bytes(event) <= MAX_EVENT_ENVELOPE_BYTES for event in baseline)
    assert recorded.payload["entries"] == []
    manifest_hash = recorded.payload["boundary_manifest_ref"]["manifest_hash"]
    assert recorded.payload["boundary_manifest_ref"]["entry_count"] == 400
    assert {event.payload["manifest_hash"] for event in chunks} == {manifest_hash}

    projection = _reduce(projection, baseline)
    attempt = execution_attempts_view(projection)["exec"]
    assert [entry.path for entry in attempt.baseline_entries] == [
        entry["path"] for entry in entries
    ]
    assert boundary_manifest_hashes_view(projection) == {manifest_hash}

    # The same manifest staged later is referenced without being written again.
    staged = _stage(projection, entries)
    assert [event.event_type for event in staged] == [
        "runner_submission_staged",
        "runner_close_requested",
    ]
    assert staged[0].payload["boundary_manifest_ref"]["manifest_hash"] == manifest_hash
    projection = _reduce(projection, staged)
    assert len(execution_attempts_view(projection)["exec"].staged_boundary_entries) == 400


def test_small_manifests_stay_inline() -> None:
    baseline = _baseline(_projection(), _entries(3))

    assert [event.event_type for event in baseline] == ["runner_baseline_recorded"]
    assert len(baseline[0].payload["entries"]) == 3
    assert baseline[0].payload.get("boundary_manifest_ref") is None


@pytest.mark.graph_qualification
def test_staging_externalizes_a_small_manifest_when_gate_evidence_fills_the_envelope() -> None:
    projection = _reduce(_projection(), _baseline(_projection(), []))
    entries = _entries(35)
    witness = {
        "schema_version": 1,
        "run_id": "run",
        "node_id": "node",
        "execution_id": "exec",
        "lease_id": "lease",
        "lease_generation": 1,
        "base_snapshot_id": "snap",
        "disposition": "passed",
        "commands": [{"stdout_tail": "a" * 13_000}],
        "baseline": {"results": [{"stdout_tail": "b" * 13_000}]},
        "validated_boundary": {
            "snapshot_id": "staged",
            "snapshot_ref": "refs/orchestrator/snapshots/staged",
            "commit_sha": OID,
            "tree_sha": OID,
            "boundary_hash": boundary_manifest_hash(OID, entries),
        },
    }
    events = _apply(
        projection,
        "stage_runner_submission",
        {
            "execution_id": "exec",
            "node_id": "node",
            "lease_id": "lease",
            "lease_generation": 1,
            "base_snapshot_id": "snap",
            "observed_graph_position": 2,
            "idempotency_key": "key",
            "payload": {},
            "is_mutating": False,
            "complete_node": False,
            "new_state": "completed",
            "staged_snapshot_id": "staged",
            "staged_tree_sha": OID,
            "boundary_hash": HASH,
            "boundary_entries": entries,
            "validation_witness": witness,
        },
    )

    assert all(_envelope_bytes(event) <= MAX_EVENT_ENVELOPE_BYTES for event in events)
    staged = next(event for event in events if event.event_type == "runner_submission_staged")
    assert staged.payload["boundary_manifest_ref"]["entry_count"] == len(entries)
    assert staged.payload["validation_witness"] == witness
    replayed = _reduce(projection, events)
    attempt = execution_attempts_view(replayed)["exec"]
    assert [entry.path for entry in attempt.staged_boundary_entries] == [
        entry["path"] for entry in entries
    ]
    assert thaw_json(attempt.validation_witness) == witness


def test_recovery_paths_from_referenced_manifests_match_inline_derivation() -> None:
    projection = _projection()
    baseline_entries = _entries(300)
    final_entries = _entries(300, fingerprint=CHANGED)
    projection = _reduce(projection, _baseline(projection, baseline_entries))
    projection = _reduce(projection, _stage(projection, _entries(300)))

    # The runner returns with a different final boundary: mismatch, then recovery.
    witnessed = _apply(
        projection,
        "witness_runner_completion",
        _witness_payload(projection, boundary_entries=final_entries),
    )

    assert [event.event_type for event in witnessed if event.event_type.startswith("runner_")][
        -2:
    ] == ["runner_boundary_mismatch", "runner_recovery_requested"]
    assert all(_envelope_bytes(event) <= MAX_EVENT_ENVELOPE_BYTES for event in witnessed)
    chunk_hashes = {
        event.payload["manifest_hash"]
        for event in witnessed
        if event.event_type == "runner_boundary_manifest_recorded"
    }
    # The final manifest is written once, then referenced by both events.
    assert len(chunk_hashes) == 1
    mismatch, recovery = witnessed[-2:]
    assert (
        mismatch.payload["boundary_manifest_ref"]["manifest_hash"]
        == recovery.payload["boundary_manifest_ref"]["manifest_hash"]
        == next(iter(chunk_hashes))
    )
    attempt = execution_attempts_view(projection)["exec"]
    assert recovery.payload["paths"] == list(
        derive_recovery_paths(
            attempt.baseline_entries, attempt.staged_boundary_entries, final_entries, []
        )
    )
    assert len(recovery.payload["paths"]) == 300
    projection = _reduce(projection, witnessed)
    assert len(execution_attempts_view(projection)["exec"].final_boundary_entries) == 300


def test_manifest_chunks_must_arrive_in_order() -> None:
    baseline = _baseline(_projection(), _entries(400))
    chunks = [
        event for event in baseline if event.event_type == "runner_boundary_manifest_recorded"
    ]

    with pytest.raises(ProjectionReplayConflictError, match="out of order"):
        reduce_event(_projection(), chunks[1])


def test_a_manifest_that_does_not_match_its_hash_is_rejected() -> None:
    baseline = _baseline(_projection(), _entries(400))
    chunks = [
        event for event in baseline if event.event_type == "runner_boundary_manifest_recorded"
    ]
    last = chunks[-1]
    tampered_entries = [dict(entry) for entry in last.payload["entries"]]
    tampered_entries[0]["fingerprint"] = CHANGED
    tampered = last.model_copy(update={"payload": {**last.payload, "entries": tampered_entries}})

    with pytest.raises(ProjectionReplayConflictError, match="does not match its hash"):
        _reduce(_projection(), [*chunks[:-1], tampered])


def test_a_reference_to_an_unrecorded_manifest_is_a_replay_conflict() -> None:
    baseline = _baseline(_projection(), _entries(400))

    with pytest.raises(ProjectionReplayConflictError, match="unrecorded boundary manifest"):
        reduce_event(_projection(), baseline[-1])


def test_recorded_manifests_survive_a_checkpoint_round_trip() -> None:
    projection = _projection()
    projection = _reduce(projection, _baseline(projection, _entries(400)))

    restored = projection_from_checkpoint(projection_to_checkpoint(projection))

    assert restored == projection
    assert boundary_manifest_hashes_view(restored) == boundary_manifest_hashes_view(projection)
