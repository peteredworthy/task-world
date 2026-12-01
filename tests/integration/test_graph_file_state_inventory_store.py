"""A file-state record whose inventory is recorded in chunks reads back complete.

The kernel test (tests/unit/test_graph_file_state_inventories.py) proves the
projection. This proves the durable store accepts the chunks and that the SQL
report reader and the node-evidence presenter still show every path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestrator.api import present_graph_node_detail
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import GraphController, GraphEventStore, seed_run

from tests.unit.graph_task_unit_harness import member_delivery_payload, unit_routine

RUN_ID = "file-state-inventory"
WORKER = "worker-s-01-t-01"
PATH_COUNT = 300


def _paths() -> list[dict[str, Any]]:
    return [
        {
            "path": f"big/file-{index:04d}.txt",
            "source": "untracked",
            "status": "untracked",
            "classification": "source",
            "size_bytes": 2,
        }
        for index in range(PATH_COUNT)
    ]


@pytest.mark.asyncio
async def test_chunked_inventory_reads_back_through_the_report_and_node_evidence(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "file-state-inventory.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
    try:
        seed = await seed_run(
            session_factory,
            unit_routine(steps=1),
            run_id=RUN_ID,
            clock=clock,
            id_gen=id_gen,
            task_units=True,
        )
        position = seed.projection_position
        for command in ("accept_run", "start"):
            position = (
                await controller.handle_command(RUN_ID, position, command)
            ).projection_position
        scheduled = await controller.handle_command(
            RUN_ID, position, "schedule_tick", {"max_grants": 1, "lease_seconds": 600}
        )
        lease = next(event for event in scheduled.events if event.event_type == "lease_granted")
        acknowledged = await controller.handle_command(
            RUN_ID,
            scheduled.projection_position,
            "acknowledge_start",
            {
                "node_id": WORKER,
                "lease_id": lease.payload["lease_id"],
                "lease_generation": lease.payload["generation"],
                "execution_id": lease.payload["execution_id"],
            },
        )
        payload = member_delivery_payload(
            await controller.read_projection(RUN_ID),
            WORKER,
            dict(lease.payload),
            verdict="pass",
            sequence=1,
            observed_graph_position=acknowledged.projection_position,
        )
        file_state = next(
            record
            for record in payload["payload"]["output_records"]
            if record["record_kind"] == "file_state"
        )
        file_state["paths"] = _paths()
        delivered = await controller.handle_command(
            RUN_ID, acknowledged.projection_position, "submit_callback", payload
        )
        assert "file_state_paths_recorded" in [event.event_type for event in delivered.events]

        async with session_factory() as session:
            store = GraphEventStore(session)
            page = await store.read_file_state_report_page(
                RUN_ID, from_position=0, limit=20, path_limit=PATH_COUNT
            )
            stored = await store.read_run(RUN_ID)

        boundary = next(
            event
            for event in page.boundaries
            if event.event_type == "file_state_accepted"
            and event.payload.get("record_id") == file_state["record_id"]
        )
        assert boundary.payload["_captured_source_entries_total"] == PATH_COUNT
        assert [entry["path"] for entry in boundary.payload["classifications"]] == [
            entry["path"] for entry in _paths()
        ]
        assert "paths_manifest_ref" not in boundary.payload

        detail = present_graph_node_detail(RUN_ID, WORKER, stored)
        assert detail is not None
        assert {len(record["paths"]) for record in detail.file_state_records} == {PATH_COUNT}
    finally:
        await engine.dispose()
