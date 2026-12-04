"""Record large runner boundary manifests once, outside their boundary events.

Every runner boundary event (baseline, staged, witnessed, finalized, mismatch,
recovery) describes the worktree with a manifest of changed paths. Inline, a
manifest above roughly 150 paths pushes its event past the 32 KiB envelope
limit, and the builder that produced it can then neither submit nor recover.

This pass runs on every command's output. A manifest larger than
`MAX_INLINE_BOUNDARY_MANIFEST_BYTES` is written once as ordered
`runner_boundary_manifest_recorded` chunks keyed by its entries hash, and the
boundary event carries only a `boundary_manifest_ref`. A manifest already
recorded in the run is referenced without being written again, so the staged,
witnessed and finalized events of one execution share a single copy. The
projection resolves references before its boundary reducers run, so kernel
recovery logic still sees complete manifests.

Even a small manifest is externalized when the complete event approaches the
envelope limit, because staged events also carry validation evidence.

File-state records carry the same kind of inventory in `paths`. A record whose
inventory, or whose whole body with its candidate inspection, would push its
event towards the envelope limit is recorded the same way, as
`file_state_paths_recorded` chunks referenced by `paths_manifest_ref`.
"""

import json
from collections.abc import Callable
from typing import Any, cast

from orchestrator.graph.boundary_types import (
    MAX_BOUNDARY_MANIFEST_CHUNK_BYTES,
    MAX_EVENT_ENVELOPE_BYTES,
    MAX_INLINE_BOUNDARY_MANIFEST_BYTES,
    MAX_INLINE_FILE_STATE_PATHS_BYTES,
    MAX_INLINE_FILE_STATE_RECORD_BYTES,
    boundary_entries_hash,
)
from orchestrator.graph.models import EventEnvelope, file_state_path_entry, file_state_paths_hash
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    boundary_manifest_hashes_view,
    file_state_path_manifest_hashes_view,
)

EventFactory = Callable[[str, dict[str, Any]], EventEnvelope]

# Persistence fills in the durable stream position after command planning.
_DURABLE_ENVELOPE_HEADROOM_BYTES = 256

BOUNDARY_MANIFEST_FIELDS = {
    "runner_baseline_recorded": "entries",
    "runner_submission_staged": "boundary_entries",
    "runner_completion_witnessed": "boundary_entries",
    "runner_execution_finalized": "boundary_entries",
    "runner_boundary_mismatch": "final_boundary_entries",
    "runner_recovery_requested": "final_boundary_entries",
}


_FILE_STATE_RECORD_EVENT_TYPES = frozenset(
    {"file_state_accepted", "file_state_rejected", "output_record_accepted"}
)


def externalize_boundary_manifests(
    projection: GraphProjection,
    output: list[EventEnvelope],
    make_event: EventFactory,
) -> list[EventEnvelope]:
    """Return the output with oversized manifests recorded once and referenced."""
    output = _externalize_file_state_paths(projection, output, make_event)
    if not any(event.event_type in BOUNDARY_MANIFEST_FIELDS for event in output):
        return output
    recorded = set(boundary_manifest_hashes_view(projection))
    result: list[EventEnvelope] = []
    for event in output:
        field = BOUNDARY_MANIFEST_FIELDS.get(event.event_type)
        raw_entries: object = event.payload.get(field) if field is not None else None
        if field is None or not isinstance(raw_entries, list) or not raw_entries:
            result.append(event)
            continue
        listed = cast(list[dict[str, Any]], raw_entries)
        if (
            _encoded_size(listed) <= MAX_INLINE_BOUNDARY_MANIFEST_BYTES
            and len(event.model_dump_json().encode("utf-8")) + _DURABLE_ENVELOPE_HEADROOM_BYTES
            <= MAX_EVENT_ENVELOPE_BYTES
        ):
            result.append(event)
            continue
        entries = sorted(listed, key=lambda entry: str(entry["path"]))
        manifest_hash = boundary_entries_hash(entries)
        if manifest_hash not in recorded:
            result.extend(_chunk_events(manifest_hash, entries, make_event))
            recorded.add(manifest_hash)
        payload: dict[str, Any] = {
            **event.payload,
            field: [],
            "boundary_manifest_ref": {
                "manifest_hash": manifest_hash,
                "entry_count": len(entries),
            },
        }
        result.append(event.model_copy(update={"payload": payload}))
    return result


def _externalize_file_state_paths(
    projection: GraphProjection,
    output: list[EventEnvelope],
    make_event: EventFactory,
) -> list[EventEnvelope]:
    if not any(_is_file_state_record_event(event) for event in output):
        return output
    recorded = set(file_state_path_manifest_hashes_view(projection))
    result: list[EventEnvelope] = []
    for event in output:
        raw_paths: object = event.payload.get("paths")
        if not _is_file_state_record_event(event) or not isinstance(raw_paths, list):
            result.append(event)
            continue
        listed = cast(list[Any], raw_paths)
        if not listed or (
            _encoded_size(listed) <= MAX_INLINE_FILE_STATE_PATHS_BYTES
            and _encoded_size(event.payload) <= MAX_INLINE_FILE_STATE_RECORD_BYTES
        ):
            result.append(event)
            continue
        entries = [file_state_path_entry(entry) for entry in listed]
        manifest_hash = file_state_paths_hash(entries)
        if manifest_hash not in recorded:
            result.extend(
                _chunk_events(manifest_hash, entries, make_event, "file_state_paths_recorded")
            )
            recorded.add(manifest_hash)
        payload: dict[str, Any] = {
            **event.payload,
            "paths": [],
            "paths_manifest_ref": {"manifest_hash": manifest_hash, "entry_count": len(entries)},
        }
        result.append(event.model_copy(update={"payload": payload}))
    return result


def _is_file_state_record_event(event: EventEnvelope) -> bool:
    if event.event_type not in _FILE_STATE_RECORD_EVENT_TYPES:
        return False
    return event.event_type != "output_record_accepted" or (
        event.payload.get("record_kind") == "file_state"
    )


def _encoded_size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def _chunk_events(
    manifest_hash: str,
    entries: list[dict[str, Any]],
    make_event: EventFactory,
    event_type: str = "runner_boundary_manifest_recorded",
) -> list[EventEnvelope]:
    chunks: list[list[dict[str, Any]]] = [[]]
    size = 0
    for entry in entries:
        entry_size = _encoded_size(entry) + 1
        if chunks[-1] and size + entry_size > MAX_BOUNDARY_MANIFEST_CHUNK_BYTES:
            chunks.append([])
            size = 0
        chunks[-1].append(entry)
        size += entry_size
    return [
        make_event(
            event_type,
            {
                "manifest_hash": manifest_hash,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "entry_count": len(entries),
                "entries": chunk,
            },
        )
        for index, chunk in enumerate(chunks)
    ]
