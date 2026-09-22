"""Pure graph-owned representations for task-region projection values."""

from __future__ import annotations

from typing import Any

from orchestrator.graph.models import TaskRegionSnapshotAuthorityProjection


def region_snapshot_representation(
    authority: TaskRegionSnapshotAuthorityProjection | None,
) -> dict[str, Any]:
    """Return the JSON representation shared by region readers.

    ``authority`` is the immutable value returned by the public projection
    query boundary.  The result is a fresh transport mapping so API response
    models and durable read-model rows can each apply their own wrapping or
    bounding without sharing mutable projection state.
    """
    if authority is None:
        return {
            "accepted_snapshot": None,
            "current_candidate_snapshot": None,
            "rejected_snapshots": [],
        }
    return {
        "accepted_snapshot": (
            authority.accepted_snapshot.model_dump(mode="json")
            if authority.accepted_snapshot is not None
            else None
        ),
        "current_candidate_snapshot": (
            authority.current_candidate_snapshot.model_dump(mode="json")
            if authority.current_candidate_snapshot is not None
            else None
        ),
        "rejected_snapshots": [
            item.model_dump(mode="json") for item in authority.rejected_snapshots
        ],
    }
