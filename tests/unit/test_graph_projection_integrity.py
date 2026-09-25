"""Focused cache-safety invariants for the immutable projection."""

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    EVENT_PAYLOAD_SPECS,
    ProjectionCheckpointIntegrityError,
    ProjectionReplayConflictError,
    edges_view,
    initial_projection,
    map_set,
    projection_from_checkpoint,
    projection_to_checkpoint,
    reduce_event,
    validate_projection_critical_invariants,
)
from tests.unit.test_graph_projection_codec import final_projection_fixture


def _event(event_type: str, payload: dict[str, Any], *, position: int) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"event-{position}",
        run_id="run-1",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=payload,
    )


def test_critical_invariants_accept_a_valid_projection() -> None:
    validate_projection_critical_invariants(final_projection_fixture())


def test_critical_invariants_reject_a_map_identity_mismatch() -> None:
    projection = final_projection_fixture()
    node_id, node = next(iter(projection.nodes.items()))
    malformed = projection.model_copy(
        update={
            "nodes": map_set(
                projection.nodes,
                node_id,
                node.model_copy(update={"spec": node.spec.model_copy(update={"node_id": "wrong"})}),
            )
        }
    )

    with pytest.raises(ProjectionCheckpointIntegrityError, match="map key"):
        validate_projection_critical_invariants(malformed)


def test_disposable_checkpoint_rebuild_input_is_not_salvaged_after_corruption() -> None:
    checkpoint = projection_to_checkpoint(final_projection_fixture(), position=7)
    corrupted = deepcopy(checkpoint)
    corrupted["state"] = []

    with pytest.raises(ValueError):
        projection_from_checkpoint(corrupted)


def test_empty_projection_has_the_critical_index_shape() -> None:
    validate_projection_critical_invariants(initial_projection())


def test_strict_authoritative_replay_accepts_wildcard_producer_class_edge() -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "check-final", "kind": "check", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )

    projection = reduce_event(
        projection,
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-class-final",
                "from_node_id": "*",
                "from_node_kind": "verifier",
                "from_node_role": "verifier",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
            },
            position=1,
        ),
        enforce_relationships=True,
    )

    edge = edges_view(projection)["edge-verifier-class-final"]
    assert edge.from_node_id == "*"
    assert edge.from_node_kind == "verifier"
    assert edge.from_node_role == "verifier"


@pytest.mark.parametrize(
    ("from_node_id", "to_node_id", "missing_relation"),
    [
        ("missing-source", "known-node", "edge source node"),
        ("known-node", "missing-target", "edge target node"),
    ],
)
def test_strict_authoritative_replay_still_rejects_dangling_literal_edge_nodes(
    from_node_id: str,
    to_node_id: str,
    missing_relation: str,
) -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "known-node", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )

    with pytest.raises(ProjectionReplayConflictError, match=missing_relation):
        reduce_event(
            projection,
            _event(
                "edge_created",
                {
                    "edge_id": "edge-dangling",
                    "from_node_id": from_node_id,
                    "from_port": "candidate",
                    "to_node_id": to_node_id,
                    "to_port": "input",
                },
                position=1,
            ),
            enforce_relationships=True,
        )


def test_strict_replay_rejects_state_change_for_unknown_node() -> None:
    with pytest.raises(ProjectionReplayConflictError, match="state change node"):
        reduce_event(
            initial_projection(),
            _event(
                "node_state_changed",
                {"node_id": "ghost", "new_state": "completed"},
                position=0,
            ),
            enforce_relationships=True,
        )


def test_strict_replay_rejects_agent_death_for_unknown_node() -> None:
    with pytest.raises(ProjectionReplayConflictError, match="agent death node"):
        reduce_event(
            initial_projection(),
            _event(
                "agent_died",
                {
                    "node_id": "ghost",
                    "lease_id": "lease-1",
                    "execution_id": "execution-1",
                    "generation": 1,
                    "reason": "process exited",
                },
                position=0,
            ),
            enforce_relationships=True,
        )


def test_replay_rejects_invalid_node_state() -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    with pytest.raises(ValueError, match="new_state"):
        reduce_event(
            projection,
            _event(
                "node_state_changed",
                {"node_id": "worker-1", "new_state": "teleported"},
                position=1,
            ),
            enforce_relationships=True,
        )


def test_strict_replay_accepts_only_the_synthetic_lifecycle_completion_producer() -> None:
    payload = {
        "record_id": "completion-1",
        "record_kind": "output",
        "record_type": "completion_decision",
        "producer_node_id": "run_lifecycle",
        "port": "completion_decision",
        "schema": "CompletionDecision",
        "value": {"status": "passed", "blockers": []},
        "provenance": {"source": "lifecycle_complete"},
    }
    reduce_event(
        initial_projection(),
        _event("output_record_accepted", payload, position=0),
        enforce_relationships=True,
    )

    for change in (
        {"producer_node_id": "unknown-node"},
        {"provenance": {"source": "unknown"}},
    ):
        with pytest.raises(ProjectionReplayConflictError, match="accepted record producer node"):
            reduce_event(
                initial_projection(),
                _event("output_record_accepted", {**payload, **change}, position=0),
                enforce_relationships=True,
            )


def test_projection_retains_record_relationships_before_strict_validation() -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    payload = {
        "record_id": "output-1",
        "record_kind": "output",
        "record_type": "semantic_artifact",
        "producer_node_id": "worker-1",
        "verification_report_record_ids": ["missing-report"],
    }
    retained = {
        field: payload[field]
        for field in EVENT_PAYLOAD_SPECS["output_record_accepted"].projection
        if field in payload
    }
    with pytest.raises(ProjectionReplayConflictError, match="accepted record reference"):
        reduce_event(
            projection,
            _event("output_record_accepted", retained, position=1),
            enforce_relationships=True,
        )


@pytest.mark.parametrize(
    ("event_type", "reference_field", "reference_value", "relation"),
    [
        ("node_created", "predecessor_node_ids", ["missing-node"], "predecessor node"),
        ("plan_region_marked_suspect", "node_ids", ["missing-node"], "suspect region node"),
        (
            "plan_region_marked_suspect",
            "region_node_ids",
            ["missing-node"],
            "suspect region node",
        ),
        (
            "node_state_changed",
            "completion_decision_record_id",
            "missing-record",
            "completion decision record",
        ),
        ("node_state_changed", "join_result_record_id", "missing-record", "join result record"),
        (
            "runtime_retry_scheduled",
            "health_evidence_record_id",
            "missing-record",
            "retry health evidence record",
        ),
    ],
)
def test_compact_replay_rejects_dangling_references(
    event_type: str,
    reference_field: str,
    reference_value: str | list[str],
    relation: str,
) -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    payload: dict[str, Any] = {
        "node_id": "worker-2" if event_type == "node_created" else "worker-1"
    }
    if event_type == "node_created":
        payload.update({"kind": "worker", "state": "planned"})
    elif event_type == "plan_region_marked_suspect":
        payload["node_id"] = "worker-1"
    elif event_type == "node_state_changed":
        payload["new_state"] = "completed"
    else:
        payload.update(
            {"lease_id": "lease-1", "generation": 1, "policy": "immediate", "reason": "retry"}
        )
    payload[reference_field] = reference_value
    retained = {
        field: payload[field]
        for field in EVENT_PAYLOAD_SPECS[event_type].projection
        if field in payload
    }
    assert reference_field in retained
    with pytest.raises(ProjectionReplayConflictError, match=relation):
        reduce_event(
            projection,
            _event(event_type, retained, position=1),
            enforce_relationships=True,
        )


@pytest.mark.parametrize(
    ("event_type", "reference_field", "reference_value"),
    [
        ("node_created", "predecessor_node_ids", ["worker-1"]),
        ("plan_region_marked_suspect", "node_ids", ["worker-1"]),
        ("plan_region_marked_suspect", "region_node_ids", ["worker-1"]),
        ("node_state_changed", "completion_decision_record_id", "record-1"),
        ("node_state_changed", "join_result_record_id", "record-1"),
        ("runtime_retry_scheduled", "health_evidence_record_id", "record-1"),
    ],
)
def test_full_and_compact_replay_agree_for_valid_references(
    event_type: str,
    reference_field: str,
    reference_value: str | list[str],
) -> None:
    projection = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    projection = reduce_event(
        projection,
        _event(
            "output_record_accepted",
            {
                "record_id": "record-1",
                "record_kind": "output",
                "record_type": "candidate",
                "candidate_id": "record-1",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "candidate"},
            },
            position=1,
        ),
        enforce_relationships=True,
    )
    payload: dict[str, Any] = {
        "node_id": "worker-2" if event_type == "node_created" else "worker-1",
        reference_field: reference_value,
    }
    if event_type == "node_created":
        payload.update({"kind": "worker", "state": "planned"})
    elif event_type == "node_state_changed":
        payload["new_state"] = "completed"
    elif event_type == "runtime_retry_scheduled":
        payload.update(
            {"lease_id": "lease-1", "generation": 1, "policy": "immediate", "reason": "retry"}
        )
    full = reduce_event(
        projection, _event(event_type, payload, position=2), enforce_relationships=True
    )
    for mode in ("projection", "summary"):
        retained = {
            field: payload[field]
            for field in getattr(EVENT_PAYLOAD_SPECS[event_type], mode)
            if field in payload
        }
        assert reference_field in retained
        compact = reduce_event(
            projection, _event(event_type, retained, position=2), enforce_relationships=True
        )
        assert compact == full


def test_requirement_revision_compact_replay_preserves_authority_and_previous_version() -> None:
    first = _event(
        "requirement_revision_recorded",
        {
            "requirement_id": "requirement-1",
            "version_id": "version-1",
            "classification": "clarification",
        },
        position=0,
    )
    projection = reduce_event(initial_projection(), first, enforce_relationships=True)
    payload = {
        "requirement_id": "requirement-1",
        "version_id": "version-2",
        "previous_version_id": "version-1",
        "classification": "semantic_change",
        "requires_authority": True,
        "authority_required_reason": "scope expanded",
        "validation_strengthening": True,
        "active": False,
        "proposal_id": "proposal-1",
    }
    full = reduce_event(
        projection,
        _event("requirement_revision_recorded", payload, position=1),
        enforce_relationships=True,
    )
    for mode in ("projection", "summary"):
        retained = {
            field: payload[field]
            for field in getattr(EVENT_PAYLOAD_SPECS["requirement_revision_recorded"], mode)
            if field in payload
        }
        assert {"previous_version_id", "proposal_id", "requires_authority"} <= retained.keys()
        compact = reduce_event(
            projection,
            _event("requirement_revision_recorded", retained, position=1),
            enforce_relationships=True,
        )
        assert compact == full


def test_strict_replay_rejects_missing_requirement_previous_version() -> None:
    with pytest.raises(ProjectionReplayConflictError, match="previous requirement version"):
        reduce_event(
            initial_projection(),
            _event(
                "requirement_revision_recorded",
                {
                    "requirement_id": "requirement-1",
                    "version_id": "version-2",
                    "previous_version_id": "missing-version",
                },
                position=0,
            ),
            enforce_relationships=True,
        )


def test_compact_replay_keeps_edge_patch_and_authority_snapshot_references() -> None:
    state = initial_projection()
    for position, node_id in enumerate(("source", "target")):
        state = reduce_event(
            state,
            _event(
                "node_created",
                {"node_id": node_id, "kind": "worker", "state": "planned"},
                position=position,
            ),
            enforce_relationships=True,
        )
    events = (
        (
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "source",
                "from_port": "candidate",
                "to_node_id": "target",
                "to_port": "input",
                "patch_id": "patch-1",
            },
        ),
        (
            "node_authority_changed",
            {
                "node_id": "target",
                "base_snapshot_selection": "rejected_candidate",
                "base_snapshot_candidate_id": "snapshot-1",
            },
        ),
    )
    for position, (event_type, payload) in enumerate(events, start=2):
        full = reduce_event(
            state, _event(event_type, payload, position=position), enforce_relationships=True
        )
        retained = {
            field: payload[field]
            for field in EVENT_PAYLOAD_SPECS[event_type].projection
            if field in payload
        }
        assert {
            field for field in payload if field.endswith("_id") or field.endswith("_selection")
        } <= retained.keys()
        compact = reduce_event(
            state, _event(event_type, retained, position=position), enforce_relationships=True
        )
        assert compact == full
        state = full


@pytest.mark.parametrize("event_type", ["file_state_accepted", "output_record_accepted"])
def test_file_state_lineage_matches_full_and_compact_replay(event_type: str) -> None:
    state = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    payload = {
        "record_id": "file-state-1",
        "record_kind": "file_state",
        "record_type": "file_state",
        "producer_node_id": "worker-1",
        "snapshot_id": "snapshot-1",
        "cleanup_id": "cleanup-1",
        "cleanup_applied_event_id": "cleanup-event-1",
        "superseded_by_record_id": "file-state-2",
        "patch_bundle_id": "bundle-1",
        "tree_snapshot_id": "tree-snapshot-1",
    }
    full = reduce_event(state, _event(event_type, payload, position=1))
    expected = {
        "cleanup_id",
        "cleanup_applied_event_id",
        "superseded_by_record_id",
        "patch_bundle_id",
        "tree_snapshot_id",
    }
    for mode in ("projection", "summary"):
        retained = {
            field: payload[field]
            for field in getattr(EVENT_PAYLOAD_SPECS[event_type], mode)
            if field in payload
        }
        assert expected <= retained.keys()
        compact = reduce_event(state, _event(event_type, retained, position=1))
        assert compact == full


def test_strict_replay_rejects_file_state_without_prior_cleanup_request() -> None:
    state = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    with pytest.raises(ProjectionReplayConflictError, match="file-state cleanup request"):
        reduce_event(
            state,
            _event(
                "file_state_accepted",
                {
                    "record_id": "file-state-1",
                    "record_kind": "file_state",
                    "record_type": "file_state",
                    "producer_node_id": "worker-1",
                    "snapshot_id": "snapshot-1",
                    "cleanup_id": "missing-cleanup",
                },
                position=1,
            ),
            enforce_relationships=True,
        )


def test_strict_replay_accepts_file_state_with_prior_cleanup_request() -> None:
    state = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    state = reduce_event(
        state,
        _event(
            "cleanup_requested",
            {"cleanup_id": "cleanup-1", "snapshot_id": "snapshot-0", "reason": "replace"},
            position=1,
        ),
        enforce_relationships=True,
    )
    state = reduce_event(
        state,
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-1",
                "snapshot_id": "snapshot-1",
                "cleanup_id": "cleanup-1",
            },
            position=2,
        ),
        enforce_relationships=True,
    )
    assert state.records.by_id["file-state-1"].cleanup_id == "cleanup-1"


@pytest.mark.parametrize(
    ("event_type", "reference_field", "missing_relation"),
    [
        ("cleanup_requested", "file_state_record_id", "cleanup file-state record"),
        ("cleanup_applied", "file_state_record_id", "cleanup file-state record"),
        ("cleanup_applied", "superseding_record_id", "cleanup superseding record"),
    ],
)
def test_strict_replay_rejects_unknown_cleanup_record_references(
    event_type: str, reference_field: str, missing_relation: str
) -> None:
    state = initial_projection()
    if event_type == "cleanup_applied":
        state = reduce_event(
            state,
            _event("cleanup_requested", {"cleanup_id": "cleanup-1"}, position=0),
            enforce_relationships=True,
        )
    payload = {"cleanup_id": "cleanup-1", reference_field: "missing-record"}
    with pytest.raises(ProjectionReplayConflictError, match=missing_relation):
        reduce_event(
            state,
            _event(event_type, payload, position=1),
            enforce_relationships=True,
        )


def test_cleanup_snapshot_reference_must_match_superseding_file_state() -> None:
    state = reduce_event(
        initial_projection(),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            position=0,
        ),
        enforce_relationships=True,
    )
    state = reduce_event(
        state,
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-2",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-1",
                "snapshot_id": "snapshot-2",
            },
            position=1,
        ),
        enforce_relationships=True,
    )
    state = reduce_event(
        state,
        _event("cleanup_requested", {"cleanup_id": "cleanup-1"}, position=2),
        enforce_relationships=True,
    )
    payload = {
        "cleanup_id": "cleanup-1",
        "superseding_record_id": "file-state-2",
        "new_snapshot_id": "wrong-snapshot",
    }
    retained = {
        field: payload[field]
        for field in EVENT_PAYLOAD_SPECS["cleanup_applied"].projection
        if field in payload
    }
    assert "new_snapshot_id" in retained
    with pytest.raises(ProjectionReplayConflictError, match="cleanup new snapshot"):
        reduce_event(
            state,
            _event("cleanup_applied", retained, position=3),
            enforce_relationships=True,
        )
