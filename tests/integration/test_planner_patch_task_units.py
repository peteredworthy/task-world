"""Planner-created units survive the real patch transaction and event replay."""

from __future__ import annotations

from pathlib import Path
import pytest

from orchestrator.config import RoutineConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    build_projection,
    compile_batch_decision,
    compile_routine,
    node_payload_view,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    instantiate_horizon_template,
)
from tests.integration.test_corrective_successor_authority import _events, _fixture

pytestmark = pytest.mark.graph_qualification


@pytest.mark.asyncio
async def test_horizon_templates_declare_their_unit_in_the_durable_transaction(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "planner-unit-horizon.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    clock = FakeClock()
    ids = SequentialIdGenerator()
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    run_id = "planner-unit-horizon"
    routine = RoutineConfig.model_validate(
        {
            "id": "planner-unit",
            "name": "Planner unit",
            "steps": [{"id": "plan", "title": "Plan", "kind": "planner"}],
        }
    )
    compiled = compile_routine(routine, clock, ids, run_id=run_id)
    # The API guard intentionally remains until two-horizon qualification.
    compiled = [
        item.model_copy(
            update={
                "payload": {
                    **item.payload,
                    "value": {**item.payload["value"], "task_units": True},
                }
            }
        )
        if item.event_type == "output_record_accepted"
        and item.payload.get("record_id") == "routine-snapshot-record"
        else item
        for item in compiled
    ]
    try:
        seed = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": compiled}
        )
        accepted = await controller.handle_command(
            run_id, seed.projection_position, "accept_run", {}
        )
        started = await controller.handle_command(run_id, accepted.projection_position, "start", {})
        region_id = "horizon-implementation"
        implementation = instantiate_horizon_template(
            "implementation_region", region_id=region_id, candidate_id="candidate-horizon"
        )
        validation = instantiate_horizon_template("validation_region", region_id=region_id)
        result = await controller.handle_command(
            run_id,
            started.projection_position,
            "submit_patch",
            {
                "patch_id": "horizon-patch",
                "base_graph_position": started.projection_position,
                "ops": [*implementation["ops"], *validation["ops"]],
            },
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=started.projection_position,
                proposed_by_node_id="planner-plan",
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert result.events[0].event_type == "graph_patch_accepted", result.events
        declared = [event for event in result.events if event.event_type == "task_unit_declared"]
        assert len(declared) == 1
        projection = await controller.read_projection(run_id)
        unit = task_units_view(projection)[region_id].unit
        assert unit.worker_node_id == f"worker-implementation-{region_id}"
        assert unit.evaluator_node_ids == (f"verifier-validation-{region_id}",)
        assert (
            node_payload_view(projection, unit.worker_node_id)["candidate_id"]
            == unit.current_candidate_id
        )
        async with sessions() as session:
            stored = await GraphEventStore(session).read_run(run_id)
        assert task_units_view(build_projection(stored))[region_id].unit == unit
        assert [event.event_type for event in stored[started.projection_position :]] == [
            event.event_type for event in result.events
        ]
        refused = await controller.handle_command(
            run_id,
            result.projection_position,
            "submit_patch",
            {
                "patch_id": "illegal-unit-extension",
                "base_graph_position": result.projection_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "unrelated-artifact",
                            "kind": "context",
                            "state": "planned",
                        },
                    },
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "illegal-extra-verifier",
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "planned",
                            "task_region_id": region_id,
                            "rubric": ["The work passes."],
                        },
                    },
                ],
            },
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=result.projection_position,
                proposed_by_node_id="planner-plan",
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert [event.event_type for event in refused.events] == ["graph_patch_rejected"]
        after_refusal = await controller.read_projection(run_id)
        assert after_refusal.nodes == projection.nodes
        assert after_refusal.topology == projection.topology
        assert task_units_view(after_refusal) == task_units_view(projection)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reliable_decision_patch_declares_its_unit_in_the_durable_transaction(
    tmp_path: Path,
) -> None:
    """Use captured, independently verified plan authority and the decision compiler."""
    fixture = _fixture()
    receipt = fixture["receipts"]["351"]
    run_id = fixture["source_run_id"]
    captured = _events()[:351]
    # The public planner-step guard remains in place through slice 8. Seed the
    # future mode explicitly in this isolated captured history to exercise the
    # patch boundary without changing the public admission policy.
    enabled = [
        item.model_copy(
            update={
                "payload": {
                    **item.payload,
                    "value": {**item.payload["value"], "task_units": True},
                }
            }
        )
        if item.event_type == "output_record_accepted"
        and item.payload.get("record_id") == "routine-snapshot-record"
        else item
        for item in captured
    ]
    engine = create_engine(tmp_path / "planner-unit-decision.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(run_id, 0, enabled)
            await session.commit()
        before = await controller.read_projection(run_id)
        decision = compile_batch_decision(
            before,
            node_id=receipt["node_id"],
            decision_request_id=receipt["decision_request_id"],
            base_graph_position=351,
            answer=receipt["answer"],
        )
        result = await controller.handle_command(
            run_id,
            351,
            "submit_patch",
            {"patch_id": decision.patch_id, "base_graph_position": 351, "ops": list(decision.ops)},
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=351,
                proposed_by_node_id=receipt["node_id"],
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert result.events[0].event_type == "graph_patch_accepted", result.events
        declared = [event for event in result.events if event.event_type == "task_unit_declared"]
        assert len(declared) == 1
        projection = await controller.read_projection(run_id)
        unit = task_units_view(projection)[declared[0].payload["unit_id"]].unit
        assert {
            node_payload_view(projection, node_id)["kind"] for node_id in unit.evaluator_node_ids
        } == {
            "verifier",
            "check",
        }
        worker = node_payload_view(projection, unit.worker_node_id)
        assert worker is not None
        assert worker["candidate_id"] == unit.current_candidate_id
        verifier = next(
            node_payload_view(projection, node_id)
            for node_id in unit.evaluator_node_ids
            if node_payload_view(projection, node_id)["kind"] == "verifier"
        )
        assert verifier is not None
        assert worker["reliable_plan_assignment_role"] == "correction_worker"
        assert verifier["reliable_plan_assignment_role"] == "verifier"
        assert (
            worker["reliable_plan_assignment_carrier"]
            == verifier["reliable_plan_assignment_carrier"]
        )

        async with sessions() as session:
            stored = await GraphEventStore(session).read_run(run_id)
        replayed = build_projection(stored)
        assert task_units_view(replayed)[declared[0].payload["unit_id"]].unit == unit
        assert [event.event_type for event in stored[351:]] == [
            event.event_type for event in result.events
        ]
    finally:
        await engine.dispose()
