"""Captured semantic-failure repairs preserve same-horizon graph authority."""

from __future__ import annotations

from collections.abc import Iterable
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    DecisionCompilation,
    EventEnvelope,
    FakeClock,
    GraphProjection,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command,
    build_projection,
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


def _stored(events: Iterable[EventEnvelope]) -> list[EventEnvelope]:
    """Captured events as the store reads them back: only decision answers keep a version."""
    return [
        event.model_copy(
            update={"payload": {k: v for k, v in event.payload.items() if k != "schema_version"}}
        )
        if event.payload.get("record_type") != "decision_answer"
        else event
        for event in events
    ]


def _project(events: Iterable[EventEnvelope]) -> GraphProjection:
    return build_projection(_stored(events))


def _created(compiled: DecisionCompilation) -> dict[str, dict[str, Any]]:
    return {
        op["node"]["node_id"]: op["node"] for op in compiled.ops if op.get("op") == "create_node"
    }


def _generated_gap_nodes() -> dict[str, dict[str, Any]]:
    """The recovery planners today's compiler creates for the captured first batch."""
    incident = _incident()
    batch = compile_batch_decision(
        _project(_events()[:145]),
        node_id=incident["initial_successor_node_id"],
        decision_request_id=incident["initial_successor_request_id"],
        base_graph_position=145,
        answer=incident["proceed_answer"],
    )
    return {
        node_id: node
        for node_id, node in _created(batch).items()
        if node.get("role") == "gap_planner"
    }


def _verified_refinement_events() -> tuple[EventEnvelope, ...]:
    """The captured run up to its verified plan refinement, as today's compiler writes it.

    The capture predates the fix for its recovery planners' horizons. The exact
    plan, failed verification, passed check and accepted refinement stay as
    captured. Only the nodes the two decisions create are compiled again.
    """
    incident, captured = _incident(), _events()

    def rewrite(nodes: dict[str, dict[str, Any]], through: int) -> list[EventEnvelope]:
        return [
            event.model_copy(
                update={"payload": {**event.payload, **nodes[event.payload["node_id"]]}}
            )
            if event.event_type == "node_created" and event.payload.get("node_id") in nodes
            else event
            for event in captured[:through]
        ]

    horizons = {
        node_id: {"planning_horizon": node["planning_horizon"]}
        for node_id, node in _generated_gap_nodes().items()
    }
    correction = compile_correction_decision(
        _project(rewrite(horizons, 281)),
        node_id=incident["gap_node_id"],
        decision_request_id=captured[313].payload["value"]["decision_request_id"],
        base_graph_position=281,
        answer=incident["amendment_answer"],
    )
    events = rewrite(horizons | _created(correction), 358)
    (evidence,) = [
        {key: value for key, value in op.items() if key != "op"}
        for op in correction.ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == incident["amendment_successor_node_id"]
        and op["to_port"] == "verification_evidence"
    ]
    record_id = evidence["accepted_record_selector"]["record_id"]
    bound = {
        "edge_id": evidence["edge_id"],
        "to_node_id": evidence["to_node_id"],
        "to_port": "verification_evidence",
        "record_ids": [record_id],
        "bound_at_position": 360,
        "record_bound_positions": {record_id: 266},
    }
    for event_type, payload in (("edge_created", evidence), ("input_bound", bound)):
        events.append(
            events[-1].model_copy(
                update={
                    "event_id": f"derived-failed-evidence-{event_type}",
                    "position": len(events) + 1,
                    "event_type": event_type,
                    "payload": payload,
                }
            )
        )
    return tuple(events)


@pytest.fixture(scope="module")
def rejected_batch() -> GraphProjection:
    """The captured run after the verifier rejected a batch whose check had passed."""
    return _project(_events()[:281])


def _correct(projection: GraphProjection) -> DecisionCompilation:
    incident = _incident()
    return compile_correction_decision(
        projection,
        node_id=incident["gap_node_id"],
        decision_request_id="captured-semantic-correction",
        base_graph_position=281,
        answer=incident["corrective_answer"],
    )


def _submit(
    projection: GraphProjection, patch_id: str, ops: Iterable[dict[str, Any]]
) -> list[EventEnvelope]:
    incident = _incident()
    return apply_command(
        projection,
        list(_events()[:281]),
        "submit_patch",
        {"patch_id": patch_id, "base_graph_position": 281, "ops": list(ops)},
        PatchCommandContext(
            run_id=incident["source_run_id"],
            current_graph_position=281,
            proposed_by_node_id=incident["gap_node_id"],
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )


def test_verified_amendment_rework_binds_exact_failed_candidate_report() -> None:
    projection = _project(_verified_refinement_events())
    resolved = resolve_batch_decision_context(
        projection, _incident()["amendment_successor_node_id"]
    )
    assert resolved.rework_failure is not None and resolved.rework_failure.outcome == "failed"
    assert any(
        item.record_id == resolved.rework_failure.record_id and item.port == "verification_evidence"
        for item in resolved.bound_inputs
    )


def test_effectful_constructor_supplies_current_horizon_to_all_recovery_planners() -> None:
    gaps = _generated_gap_nodes()
    assert len(gaps) == 3
    assert all(node.get("planning_horizon") == 1 for node in gaps.values())


def test_semantic_verification_failure_can_bind_passed_check_without_relabeling_it_failed(
    rejected_batch: GraphProjection,
) -> None:
    compiled = _correct(rejected_batch)
    worker = next(node for node in _created(compiled).values() if node.get("kind") == "worker")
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
    events = _submit(rejected_batch, compiled.patch_id, compiled.ops)
    assert events[0].event_type == "graph_patch_accepted", events


def test_passed_correction_evidence_cannot_be_claimed_as_failed_check_ids(
    rejected_batch: GraphProjection,
) -> None:
    compiled = _correct(rejected_batch)
    ops = deepcopy(list(compiled.ops))
    worker = next(
        op["node"]
        for op in ops
        if op.get("op") == "create_node" and op["node"].get("kind") == "worker"
    )
    worker["failed_check_record_ids"] = list(worker["evidence_check_record_ids"])
    events = _submit(rejected_batch, compiled.patch_id, ops)
    assert not any(event.event_type == "graph_patch_accepted" for event in events)
    assert any(event.event_type == "graph_patch_rejected" for event in events)
