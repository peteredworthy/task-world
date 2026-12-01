"""Large file-state path inventories are recorded once and inlined on replay (defect 3).

A file-state record lists every changed path. Inline, an inventory above
roughly 100 paths pushed `file_state_accepted` past the 32 KiB envelope, so a
large change could stage but never finalize.
"""

from __future__ import annotations

from typing import Any

import pytest

from orchestrator.graph import (
    MAX_EVENT_ENVELOPE_BYTES,
    EventEnvelope,
    FileStateRecord,
    ProjectionReplayConflictError,
    file_state_path_manifest_hashes_view,
    file_state_records_view,
    inline_recorded_file_state_paths,
    reduce_event,
)

from tests.unit.graph_task_unit_harness import (
    CommandResult,
    UnitInvariantOracle,
    UnitRun,
    member_delivery_payload,
    rejections,
    unit_routine,
)

WORKER = "worker-s-01-t-01"


def _paths(count: int) -> list[dict[str, Any]]:
    # Deliberately not path-sorted: the recorded order is part of the record.
    return [
        {
            "path": f"big/{(index * 7919) % count:04d}-file.txt",
            "source": "untracked",
            "status": "untracked",
            "classification": "source",
            "size_bytes": 2,
        }
        for index in range(count)
    ]


def _deliver_with_inventory(run: UnitRun, paths: list[dict[str, Any]]) -> CommandResult:
    assert run.tick() == [WORKER]
    payload = member_delivery_payload(
        run.projection,
        WORKER,
        run.leases.pop(WORKER),
        verdict="pass",
        sequence=1,
        observed_graph_position=len(run.events) - 1,
    )
    file_state = next(
        record
        for record in payload["payload"]["output_records"]
        if record["record_kind"] == "file_state"
    )
    file_state["paths"] = paths
    result = run.command("submit_callback", payload)
    assert not rejections(result), [event.payload for event in rejections(result)]
    return result


def _run() -> UnitRun:
    run = UnitRun(unit_routine(steps=1))
    run.after_command.append(UnitInvariantOracle())
    return run.start()


def _file_state_id(result: CommandResult) -> str:
    return next(
        str(event.payload["record_id"])
        for event in result.events
        if event.event_type == "file_state_accepted"
    )


def test_a_300_path_inventory_fits_the_envelope_and_replays_in_order() -> None:
    run = _run()
    paths = _paths(300)

    result = _deliver_with_inventory(run, paths)

    chunks = [event for event in result.events if event.event_type == "file_state_paths_recorded"]
    assert len(chunks) > 1
    assert all(
        len(event.model_dump_json().encode("utf-8")) <= MAX_EVENT_ENVELOPE_BYTES
        for event in result.events
    )
    referencing = [event for event in result.events if "paths_manifest_ref" in event.payload]
    assert referencing and all(event.payload["paths"] == [] for event in referencing)
    record = file_state_records_view(run.projection)[_file_state_id(result)]
    assert record.paths_manifest_ref is None
    assert [entry.path for entry in record.paths] == [entry["path"] for entry in paths]
    assert record.paths == FileStateRecord.model_validate({**_inline(result), "paths": paths}).paths
    assert len(file_state_path_manifest_hashes_view(run.projection)) == 1


def _inline(result: CommandResult) -> dict[str, Any]:
    event = next(event for event in result.events if event.event_type == "file_state_accepted")
    return {key: value for key, value in event.payload.items() if key != "paths_manifest_ref"}


def test_small_inventories_stay_inline() -> None:
    run = _run()

    result = _deliver_with_inventory(run, _paths(5))

    assert not [event for event in result.events if event.event_type == "file_state_paths_recorded"]
    accepted = next(event for event in result.events if event.event_type == "file_state_accepted")
    assert len(accepted.payload["paths"]) == 5
    assert "paths_manifest_ref" not in accepted.payload


def test_readers_holding_the_events_can_inline_a_referenced_inventory() -> None:
    run = _run()
    paths = _paths(300)
    result = _deliver_with_inventory(run, paths)
    accepted = next(event for event in result.events if event.event_type == "file_state_accepted")

    inlined = inline_recorded_file_state_paths(dict(accepted.payload), run.events)
    unresolved = inline_recorded_file_state_paths(dict(accepted.payload), [accepted])

    assert [entry["path"] for entry in inlined["paths"]] == [entry["path"] for entry in paths]
    assert "paths_manifest_ref" not in inlined
    # Without the chunks the reference stays visible rather than an empty inventory.
    assert unresolved == accepted.payload


def test_a_tampered_inventory_chunk_is_rejected_on_replay() -> None:
    run = _run()
    result = _deliver_with_inventory(run, _paths(300))
    chunks = [event for event in result.events if event.event_type == "file_state_paths_recorded"]
    last = chunks[-1]
    entries = [dict(entry) for entry in last.payload["entries"]]
    entries[0]["size_bytes"] = 999
    tampered: list[EventEnvelope] = [
        *chunks[:-1],
        last.model_copy(update={"payload": {**last.payload, "entries": entries}}),
    ]
    projection = UnitRun(unit_routine(steps=1)).projection

    with pytest.raises(ProjectionReplayConflictError, match="does not match its hash"):
        for event in tampered:
            projection = reduce_event(projection, event)
