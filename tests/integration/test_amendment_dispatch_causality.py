"""Captured semantic-failure repairs preserve same-horizon graph authority."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    compile_batch_decision,
    compile_correction_decision,
    resolve_batch_decision_context,
)
from orchestrator.graph_runtime import (
    CompressedDecisionPrefix,
    GraphController,
    GraphEventStore,
    decode_decision_prefix,
)


pytestmark = pytest.mark.graph_qualification


def _incident() -> dict[str, Any]:
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/graph/amendment_dispatch_d19bb908.json").read_text()
    )


def _events() -> tuple[Any, ...]:
    fixture = _incident()
    encoded = CompressedDecisionPrefix.model_validate(fixture["lossless_prefix"])
    return decode_decision_prefix(
        encoded,
        graph_position=encoded.event_count,
        run_id=fixture["source_run_id"],
        expected_hash=encoded.decoded_sha256,
    )


async def _load(root: Path, through: int, *, events: tuple[Any, ...] | None = None):
    engine = create_engine(root / "captured.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await GraphEventStore(session).append_events(
            _incident()["source_run_id"], 0, list((events or _events())[:through])
        )
        await session.commit()
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    return engine, sessions, controller


async def _generated_gap_nodes(root: Path) -> dict[str, dict[str, Any]]:
    engine, _sessions, controller = await _load(root, 145)
    try:
        incident = _incident()
        projection = await controller.read_projection(incident["source_run_id"])
        compiled = compile_batch_decision(
            projection,
            node_id=incident["initial_successor_node_id"],
            decision_request_id=incident["initial_successor_request_id"],
            base_graph_position=145,
            answer=incident["proceed_answer"],
        )
        return {
            op["node"]["node_id"]: op["node"]
            for op in compiled.ops
            if op.get("op") == "create_node" and op["node"].get("role") == "gap_planner"
        }
    finally:
        await engine.dispose()


async def _verified_rework_events(root: Path) -> tuple[Any, ...]:
    generation = root / "producer"
    generation.mkdir()
    gaps = await _generated_gap_nodes(generation)
    seed = tuple(
        event.model_copy(
            update={
                "payload": {
                    **event.payload,
                    "planning_horizon": gaps[event.payload["node_id"]].get("planning_horizon"),
                }
            }
        )
        if event.event_type == "node_created" and event.payload.get("node_id") in gaps
        else event
        for event in _events()
    )
    setup = root / "amendment"
    setup.mkdir()
    engine, _sessions, controller = await _load(setup, 281, events=seed)
    try:
        fixture = _incident()
        projection = await controller.read_projection(fixture["source_run_id"])
        request_id = seed[313].payload["value"]["decision_request_id"]
        compiled = compile_correction_decision(
            projection,
            node_id=fixture["gap_node_id"],
            decision_request_id=request_id,
            base_graph_position=281,
            answer=fixture["amendment_answer"],
        )
        nodes = {
            op["node"]["node_id"]: op["node"]
            for op in compiled.ops
            if op.get("op") == "create_node"
        }
        assert fixture["amendment_successor_node_id"] in nodes
        events = [
            event.model_copy(
                update={"payload": {**event.payload, **nodes[event.payload["node_id"]]}}
            )
            if event.event_type == "node_created" and event.payload.get("node_id") in nodes
            else event
            for event in seed[:358]
        ]
        edge = next(
            op
            for op in compiled.ops
            if op.get("op") == "create_edge"
            and op.get("to_node_id") == fixture["amendment_successor_node_id"]
            and op.get("to_port") == "verification_evidence"
        )
        events.append(
            events[-1].model_copy(
                update={
                    "event_id": "derived-failed-evidence-edge",
                    "position": 359,
                    "event_type": "edge_created",
                    "payload": {key: value for key, value in edge.items() if key != "op"},
                }
            )
        )
        record_id = edge["accepted_record_selector"]["record_id"]
        events.append(
            events[-1].model_copy(
                update={
                    "event_id": "derived-failed-evidence-bound",
                    "position": 360,
                    "event_type": "input_bound",
                    "payload": {
                        "edge_id": edge["edge_id"],
                        "to_node_id": edge["to_node_id"],
                        "to_port": "verification_evidence",
                        "record_ids": [record_id],
                        "bound_at_position": 360,
                        "record_bound_positions": {record_id: 266},
                    },
                }
            )
        )
        return tuple(events)
    finally:
        await engine.dispose()


async def test_verified_amendment_rework_binds_exact_failed_candidate_report(
    tmp_path: Path,
) -> None:
    events = await _verified_rework_events(tmp_path)
    target = tmp_path / "proof"
    target.mkdir()
    engine, _sessions, controller = await _load(target, len(events), events=events)
    try:
        fixture = _incident()
        projection = await controller.read_projection(fixture["source_run_id"])
        resolved = resolve_batch_decision_context(
            projection, fixture["amendment_successor_node_id"]
        )
        assert resolved.rework_failure is not None and resolved.rework_failure.outcome == "failed"
        assert any(
            item.record_id == resolved.rework_failure.record_id
            and item.port == "verification_evidence"
            for item in resolved.bound_inputs
        )
    finally:
        await engine.dispose()


async def test_effectful_constructor_supplies_current_horizon_to_all_recovery_planners(
    tmp_path: Path,
) -> None:
    gaps = await _generated_gap_nodes(tmp_path)
    assert len(gaps) == 3
    assert all(node.get("planning_horizon") == 1 for node in gaps.values())


async def test_semantic_verification_failure_can_bind_passed_check_without_relabeling_it_failed(
    tmp_path: Path,
) -> None:
    engine, _sessions, controller = await _load(tmp_path, 281)
    try:
        incident = _incident()
        projection = await controller.read_projection(incident["source_run_id"])
        compiled = compile_correction_decision(
            projection,
            node_id=incident["gap_node_id"],
            decision_request_id="captured-semantic-correction",
            base_graph_position=281,
            answer=incident["corrective_answer"],
        )
        worker = next(
            op["node"]
            for op in compiled.ops
            if op.get("op") == "create_node" and op["node"].get("kind") == "worker"
        )
        assert worker["correction_trigger"] == "failed_semantic_verification"
        assert worker["failed_check_record_ids"] == []
        assert worker["evidence_check_record_ids"]
        check_edges = [
            op
            for op in compiled.ops
            if op.get("op") == "create_edge"
            and op.get("to_node_id") == worker["node_id"]
            and op.get("to_port") == "check_result"
        ]
        assert all(edge["accepted_record_selector"]["status"] == "passed" for edge in check_edges)
        applied = await controller.handle_command(
            incident["source_run_id"],
            281,
            "submit_patch",
            {"patch_id": compiled.patch_id, "base_graph_position": 281, "ops": list(compiled.ops)},
            context=PatchCommandContext(
                run_id=incident["source_run_id"],
                current_graph_position=281,
                proposed_by_node_id=incident["gap_node_id"],
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert applied.events[0].event_type == "graph_patch_accepted", applied.events
    finally:
        await engine.dispose()


async def test_passed_correction_evidence_cannot_be_claimed_as_failed_check_ids(
    tmp_path: Path,
) -> None:
    engine, _sessions, controller = await _load(tmp_path, 281)
    try:
        incident = _incident()
        projection = await controller.read_projection(incident["source_run_id"])
        compiled = compile_correction_decision(
            projection,
            node_id=incident["gap_node_id"],
            decision_request_id="forged-failure",
            base_graph_position=281,
            answer=incident["corrective_answer"],
        )
        ops = deepcopy(list(compiled.ops))
        worker = next(
            op["node"]
            for op in ops
            if op.get("op") == "create_node" and op["node"].get("kind") == "worker"
        )
        worker["failed_check_record_ids"] = list(worker["evidence_check_record_ids"])
        applied = await controller.handle_command(
            incident["source_run_id"],
            281,
            "submit_patch",
            {"patch_id": compiled.patch_id, "base_graph_position": 281, "ops": ops},
            context=PatchCommandContext(
                run_id=incident["source_run_id"],
                current_graph_position=281,
                proposed_by_node_id=incident["gap_node_id"],
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert not any(event.event_type == "graph_patch_accepted" for event in applied.events)
        assert any(event.event_type == "graph_patch_rejected" for event in applied.events)
    finally:
        await engine.dispose()
