"""Task-unit revision through the real controller and durable event store.

The pure-kernel suite (tests/unit/test_graph_task_units.py) proves the loop's
logic. This test proves the durable path accepts it: the new events validate,
append with relationship enforcement, and replay to the same projection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    GraphProjection,
    SequentialIdGenerator,
    TaskUnitFacts,
    node_states_view,
    task_units_view,
)
from orchestrator.graph_runtime import GraphController, GraphEventStore, seed_run
from orchestrator.graph_runtime.controller import rebuild_projection

from tests.unit.graph_task_unit_harness import Verdict, member_delivery_payload, unit_routine

RUN_ID = "durable-units"
S1_WORKER = "worker-s-01-t-01"
S1_VERIFIER = "verifier-s-01-t-01"
S1_CHECK = "check-s-01-t-01-auto_verify-lint"
S2_WORKER = "worker-s-02-t-02"


def _unit(projection: GraphProjection, worker_node_id: str) -> TaskUnitFacts:
    return next(
        facts
        for facts in task_units_view(projection).values()
        if facts.unit.worker_node_id == worker_node_id
    )


class _DurableUnitRun:
    def __init__(self, controller: GraphController, position: int) -> None:
        self.controller = controller
        self.position = position
        self.leases: dict[str, dict[str, Any]] = {}
        self.sequence = 0
        self.event_types: list[str] = []

    async def command(self, command_type: str, payload: dict[str, Any]) -> list[Any]:
        result = await self.controller.handle_command(RUN_ID, self.position, command_type, payload)
        self.position = result.projection_position
        self.event_types.extend(event.event_type for event in result.events)
        return list(result.events)

    async def tick(self) -> list[str]:
        events = await self.command("schedule_tick", {"max_grants": 10, "lease_seconds": 600})
        leased: list[str] = []
        for event in events:
            if event.event_type != "lease_granted":
                continue
            node_id = str(event.payload["node_id"])
            self.leases[node_id] = dict(event.payload)
            await self.command(
                "acknowledge_start",
                {
                    "node_id": node_id,
                    "lease_id": event.payload["lease_id"],
                    "lease_generation": event.payload["generation"],
                    "execution_id": event.payload["execution_id"],
                },
            )
            leased.append(node_id)
        return sorted(leased)

    async def deliver(self, node_id: str, verdict: Verdict = "pass") -> None:
        self.sequence += 1
        projection = await self.controller.read_projection(RUN_ID)
        payload = member_delivery_payload(
            projection,
            node_id,
            self.leases.pop(node_id),
            verdict=verdict,
            sequence=self.sequence,
            observed_graph_position=self.position,
        )
        events = await self.command("submit_callback", payload)
        assert [event.event_type for event in events][0] == "callback_accepted", events


@pytest.mark.asyncio
async def test_task_unit_revision_round_trips_through_the_durable_store(tmp_path: Path) -> None:
    clock = FakeClock()
    id_gen = SequentialIdGenerator()
    engine = create_engine(tmp_path / "task-units.db")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
    try:
        seed = await seed_run(
            session_factory,
            unit_routine(steps=2),
            run_id=RUN_ID,
            clock=clock,
            id_gen=id_gen,
            task_units=True,
        )
        run = _DurableUnitRun(controller, seed.projection_position)
        await run.command("accept_run", {})
        await run.command("start", {})

        assert await run.tick() == [S1_WORKER]
        await run.deliver(S1_WORKER)
        candidate_one_snapshot = _unit(
            await controller.read_projection(RUN_ID), S1_WORKER
        ).current_candidate_snapshot_id
        assert candidate_one_snapshot is not None
        assert await run.tick() == [S1_CHECK, S1_VERIFIER]
        await run.deliver(S1_CHECK, "pass")
        await run.deliver(S1_VERIFIER, "fail")

        assert await run.tick() == [S1_WORKER]
        assert run.leases[S1_WORKER]["base_snapshot_id"] == candidate_one_snapshot
        await run.deliver(S1_WORKER)
        assert await run.tick() == [S1_CHECK, S1_VERIFIER]
        await run.deliver(S1_CHECK, "pass")
        await run.deliver(S1_VERIFIER, "pass")

        assert await run.tick() == [S2_WORKER]

        live = await controller.read_projection(RUN_ID)
        async with session_factory() as session:
            stored = await GraphEventStore(session).read_run(RUN_ID)
        replayed = rebuild_projection(stored)

        assert [stored_event.event_type for stored_event in stored].count("task_unit_declared") == 2
        assert {"task_revision_opened", "task_unit_closed"} <= set(run.event_types)
        assert task_units_view(replayed) == task_units_view(live)
        first_unit = _unit(replayed, S1_WORKER)
        assert (first_unit.unit.status, first_unit.unit.revision) == ("closed", 2)
        assert node_states_view(replayed)[S1_WORKER] == "completed"
    finally:
        await engine.dispose()
