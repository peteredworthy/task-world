"""Source-bound normative task evidence for reliable-plan decision packets."""

from __future__ import annotations

from typing import Any

from orchestrator.graph.models import RoutineSnapshotRecord
from orchestrator.graph.projection_collections import thaw_json
from orchestrator.graph.projection_queries import output_record_payload_view
from orchestrator.graph.projections import GraphProjection


def frozen_feature_specification(
    projection: GraphProjection, routine_snapshot_record_id: str
) -> dict[str, Any]:
    """Read only the exact bound snapshot, never live config or model-authored prose."""
    snapshot = output_record_payload_view(projection, routine_snapshot_record_id)
    result: dict[str, Any] = {
        "source_record_id": routine_snapshot_record_id,
        "source_field": "value.dynamic_feature",
        "availability": "unavailable",
        "path": None,
        "content": None,
    }
    if not isinstance(snapshot, RoutineSnapshotRecord):
        result["unavailable_reason"] = "bound_routine_snapshot_unavailable"
        return result
    raw_feature = snapshot.value.dynamic_feature
    feature = dict(raw_feature) if isinstance(raw_feature, dict) else thaw_json(raw_feature)
    if not isinstance(feature, dict):
        result["unavailable_reason"] = "frozen_feature_specification_not_declared"
        return result
    path = feature.get("feature_spec_path")
    content = feature.get("feature_spec_content")
    if isinstance(path, str):
        result["path"] = path
    if isinstance(content, str):
        result["content"] = content
    if isinstance(path, str) and path.strip() and isinstance(content, str) and content.strip():
        result["availability"] = "available"
    else:
        result["unavailable_reason"] = "frozen_feature_specification_incomplete"
    return result
