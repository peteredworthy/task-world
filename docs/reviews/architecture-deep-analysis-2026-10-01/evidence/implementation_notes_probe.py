"""Reproduce implementation_notes loss at the persisted graph projection boundary.

Run from the repository root with:
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD uv run --no-sync --offline python docs/reviews/architecture-deep-analysis-2026-10-01/evidence/implementation_notes_probe.py

Uses a disposable in-memory SQLite database and a canonical node_created event.
It does not contact the live server or any model provider.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from orchestrator.db import init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    build_projection,
    compile_batch_decision,
    node_payload_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphEventStore,
    render_graph_node_prompt,
)

from tests.unit.test_graph_decisions import decision_successor_events


async def main() -> None:
    run_id = "implementation-notes-probe"
    intended_notes = "Use the existing parser."
    producer_projection = build_projection(decision_successor_events())
    compiled = compile_batch_decision(
        producer_projection,
        node_id="planner-plan",
        decision_request_id="implementation-notes-probe-request",
        base_graph_position=len(decision_successor_events()),
        answer={"disposition": "proceed", "implementation_notes": intended_notes},
    )
    producer_worker = next(
        operation["node"]
        for operation in compiled.ops
        if operation.get("op") == "create_node"
        and operation["node"].get("kind") == "worker"
        and operation["node"].get("semantic_stage") == "effectful_batch"
    )
    producer_operation = next(
        operation
        for operation in compiled.ops
        if operation.get("op") == "create_node"
        and operation["node"].get("node_id") == producer_worker["node_id"]
    )
    events = [
        EventEnvelope.model_validate(
            {
                "event_id": "probe-run-active",
                "run_id": run_id,
                "position": 0,
                "event_type": "run_lifecycle_changed",
                "schema_version": 1,
                "actor": {"kind": "controller"},
                "timestamp": datetime(2026, 10, 1, tzinfo=UTC),
                "payload": {
                    "command_type": "start",
                    "from_state": "draft",
                    "to_state": "active",
                    "trigger": "probe",
                },
            }
        ),
        EventEnvelope.model_validate(
            {
                "event_id": "probe-planner-created",
                "run_id": run_id,
                "position": 1,
                "event_type": "node_created",
                "schema_version": 1,
                "actor": {"kind": "controller"},
                "timestamp": datetime(2026, 10, 1, tzinfo=UTC),
                "payload": {
                    "node_id": "planner-plan",
                    "kind": "planner",
                    "role": "planner",
                    "state": "running",
                    "task_region_id": "probe",
                },
            }
        ),
        EventEnvelope.model_validate(
            {
                "event_id": "probe-worker-created",
                "run_id": run_id,
                "position": 2,
                "event_type": "node_created",
                "schema_version": 1,
                "actor": {"kind": "controller"},
                "timestamp": datetime(2026, 10, 1, tzinfo=UTC),
                "payload": {
                    "node_id": "worker-effectful-batch",
                    "kind": "worker",
                    "role": "builder",
                    "state": "ready",
                    "task_region_id": "probe",
                    "implementation_notes": intended_notes,
                    "objective": "Implement the accepted plan.",
                    "access_mode": "write",
                    "acceptance": ["The change passes validation."],
                    "work_mode": "execute",
                },
            }
        ),
    ]

    source_projection = build_projection(events)
    source_node = node_payload_view(source_projection, "worker-effectful-batch") or {}
    source_context = GraphDispatchContext(
        run_id=run_id,
        node_id="worker-effectful-batch",
        node_kind="worker",
        node_payload=source_node,
        requirements=[],
        worktree_path="/tmp/probe",
        lease_id="probe-lease",
        lease_generation=1,
        execution_id="probe-execution",
        base_snapshot_id="probe-snapshot",
        dispatch_event_id="probe-dispatch",
        graph_projection=source_projection,
        graph_events=events,
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        controller_run_id = "implementation-notes-controller-probe"
        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(session).append_events(
                    controller_run_id,
                    0,
                    [
                        event.model_copy(update={"run_id": controller_run_id})
                        for event in events[:2]
                    ],
                )
        controller = GraphController(
            session_factory,
            FakeClock(),
            SequentialIdGenerator(),
            auto_dispatch=False,
        )
        controller_result = await controller.handle_command(
            controller_run_id,
            2,
            "submit_patch",
            {
                "patch_id": compiled.patch_id,
                "base_graph_position": 2,
                "ops": [producer_operation],
            },
            context=PatchCommandContext(
                run_id=controller_run_id,
                current_graph_position=2,
                actor=Actor(kind=ActorKind.CONTROLLER),
                proposed_by_node_id="planner-plan",
                actor_role="planner",
            ),
        )

        async with session_factory() as session:
            async with session.begin():
                await GraphEventStore(session).append_events(run_id, 0, events)

        async with session_factory() as session:
            store = GraphEventStore(session)
            stored_events = await store.read_run(run_id)
            persisted_projection, tail, position = await store.load_projection_with_tail(
                run_id, persist_checkpoint=False
            )
            persisted_node = node_payload_view(persisted_projection, "worker-effectful-batch") or {}

        stored_worker = next(
            event
            for event in stored_events
            if event.event_type == "node_created"
            and event.payload.get("node_id") == "worker-effectful-batch"
        )
        persisted_context = GraphDispatchContext(
            run_id=run_id,
            node_id="worker-effectful-batch",
            node_kind="worker",
            node_payload=persisted_node,
            requirements=[],
            worktree_path="/tmp/probe",
            lease_id="probe-lease",
            lease_generation=1,
            execution_id="probe-execution",
            base_snapshot_id="probe-snapshot",
            dispatch_event_id="probe-dispatch",
            graph_projection=persisted_projection,
            graph_events=tail,
            graph_position=position,
        )
        source_prompt = render_graph_node_prompt(source_context)
        persisted_prompt = render_graph_node_prompt(persisted_context)
        print(
            json.dumps(
                {
                    "intended_text": intended_notes,
                    "reliable_plan_compiler_emits_text": producer_worker.get("implementation_notes"),
                    "minimal_controller_patch_result": [
                        {"event_type": event.event_type, "payload": event.payload}
                        for event in controller_result.events
                    ],
                    "full_event_after_store_read": stored_worker.payload.get("implementation_notes"),
                    "fresh_session_runtime_tail_length": len(tail),
                    "in_memory_node_payload": source_node.get("implementation_notes"),
                    "fresh_session_node_payload": persisted_node.get("implementation_notes"),
                    "source_node_present": node_payload_view(source_projection, "worker-effectful-batch") is not None,
                    "persisted_node_present": node_payload_view(persisted_projection, "worker-effectful-batch") is not None,
                    "source_prompt_contains_text": intended_notes in source_prompt,
                    "fresh_session_prompt_contains_text": intended_notes in persisted_prompt,
                    "position": position,
                    "source_projection_text": source_node.get("implementation_notes"),
                    "persisted_projection_text": persisted_node.get("implementation_notes"),
                },
                sort_keys=True,
                indent=2,
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
