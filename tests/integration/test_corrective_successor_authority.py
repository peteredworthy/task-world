"""Captured corrective work must advance with its exact active plan authority."""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
from typing import Any

import pytest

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
    compile_batch_decision,
    compile_verification_decision,
    input_bindings_view,
    node_payload_view,
    output_record_payloads_view,
    resolve_batch_decision_context,
)
from orchestrator.graph_runtime import (
    CompressedDecisionPrefix,
    GraphDispatchContext,
    decode_decision_prefix,
    render_graph_node_prompt,
)
from tests.integration.test_amendment_dispatch_causality import _project
from tests.unit.graph_task_unit_harness import durable_event

pytestmark = pytest.mark.graph_qualification


def _fixture() -> dict[str, Any]:
    return json.loads(
        (
            Path(__file__).parents[1] / "fixtures/graph/corrective_successor_ebe949d5.json"
        ).read_text()
    )


def _events() -> list[EventEnvelope]:
    fixture = _fixture()
    encoded = CompressedDecisionPrefix.model_validate(fixture["lossless_prefix"])
    return list(
        decode_decision_prefix(
            encoded,
            graph_position=451,
            run_id=fixture["source_run_id"],
            expected_hash=encoded.decoded_sha256,
        )
    )


def _rework(events: list[EventEnvelope]) -> tuple[GraphProjection, DecisionCompilation]:
    """The run after `events`, and what the captured planner's answer compiles to there."""
    projection = _project(events)
    receipt = _fixture()["receipts"]["351"]
    return projection, compile_batch_decision(
        projection,
        node_id=receipt["node_id"],
        decision_request_id=receipt["decision_request_id"],
        base_graph_position=len(events),
        answer=receipt["answer"],
    )


@pytest.fixture(scope="module")
def rework() -> tuple[GraphProjection, DecisionCompilation]:
    """The captured run where its amended plan is ready to be reworked."""
    return _rework(_events()[:351])


def _submit(
    projection: GraphProjection, patch_id: str, ops: Sequence[dict[str, Any]]
) -> list[EventEnvelope]:
    fixture = _fixture()
    return apply_command(
        projection,
        _events()[:351],
        "submit_patch",
        {"patch_id": patch_id, "base_graph_position": 351, "ops": list(ops)},
        PatchCommandContext(
            run_id=fixture["source_run_id"],
            current_graph_position=351,
            proposed_by_node_id=fixture["receipts"]["351"]["node_id"],
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )


def test_captured_amendment_rework_builds_exact_next_batch_authority(
    rework: tuple[GraphProjection, DecisionCompilation],
) -> None:
    fixture = _fixture()
    projection, compiled = rework
    successor = next(
        op["node"]
        for op in compiled.ops
        if op.get("op") == "create_node" and op["node"]["node_id"] == fixture["successor_node_id"]
    )
    assert successor["planning_horizon"] == 2
    assert successor["scope"] == "dependent"
    selectors = {
        op["to_port"]: op["accepted_record_selector"]
        for op in compiled.ops
        if op.get("op") == "create_edge" and op["to_node_id"] == successor["node_id"]
    }
    assert selectors["semantic_artifact"]["record_id"] == fixture["amended_plan_record_id"]
    assert (
        selectors["plan_verification_report"]["record_id"]
        == fixture["amended_plan_verification_record_id"]
    )
    assert selectors["requirement_1"]["record_id"] == "requirement-dynamic-feature-acceptance"
    events = _submit(projection, compiled.patch_id, compiled.ops)
    assert events[0].event_type == "graph_patch_accepted", events


def _append(events: list[EventEnvelope], event_type: str, payload: dict[str, Any]) -> None:
    position = len(events) + 1
    event = events[-1].model_copy(
        update={
            "event_id": f"proof-{event_type}-{position}",
            "event_type": event_type,
            "payload": payload,
        }
    )
    events.append(durable_event(event, position))


def _consumer_projection(source: GraphProjection, compiled: DecisionCompilation) -> GraphProjection:
    """Replay captured work; substitute generated successor authority, then consume it."""
    fixture = _fixture()
    successor = next(
        op["node"]
        for op in compiled.ops
        if op.get("op") == "create_node" and op["node"]["node_id"] == fixture["successor_node_id"]
    )
    events = _events()
    events = [
        event.model_copy(update={"payload": {**event.payload, **successor}})
        if event.event_type == "node_created"
        and event.payload.get("node_id") == successor["node_id"]
        else event
        for event in events
    ]
    records = output_record_payloads_view(source)
    for op in compiled.ops:
        if (
            op.get("op") != "create_edge"
            or op["to_node_id"] != successor["node_id"]
            or op["to_port"]
            not in {"semantic_artifact", "plan_verification_report", "requirement_1"}
        ):
            continue
        _append(events, "edge_created", {key: value for key, value in op.items() if key != "op"})
        record_id = op["accepted_record_selector"]["record_id"]
        _append(
            events,
            "input_bound",
            {
                "edge_id": op["edge_id"],
                "to_node_id": successor["node_id"],
                "to_port": op["to_port"],
                "record_ids": [record_id],
                "bound_at_position": len(events) + 1,
                "record_bound_positions": {record_id: records[record_id].graph_position},
            },
        )
    corrected = _project(events)
    receipt = fixture["receipts"]["451"]
    report = compile_verification_decision(
        corrected,
        node_id=receipt["node_id"],
        decision_request_id=receipt["decision_request_id"],
        base_graph_position=len(events),
        answer=receipt["answer"],
    ).verification_record
    assert report is not None and report.outcome == "passed"
    _append(
        events,
        "output_record_accepted",
        report.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    edge = next(
        event.payload
        for event in events
        if event.event_type == "edge_created"
        and event.payload.get("to_node_id") == successor["node_id"]
        and event.payload.get("to_port") == "verification_report"
    )
    _append(
        events,
        "input_bound",
        {
            "edge_id": edge["edge_id"],
            "to_node_id": successor["node_id"],
            "to_port": "verification_report",
            "record_ids": [report.record_id],
            "bound_at_position": len(events) + 1,
            "record_bound_positions": {report.record_id: len(events)},
        },
    )
    return _project(events)


def test_native_successor_consumes_active_amended_plan_and_dependent_scope(
    tmp_path: Path, rework: tuple[GraphProjection, DecisionCompilation]
) -> None:
    fixture = _fixture()
    projection = _consumer_projection(*rework)
    context = resolve_batch_decision_context(projection, fixture["successor_node_id"])
    assert context.plan_record_id == fixture["amended_plan_record_id"]
    assert context.plan_verification_record_id == fixture["amended_plan_verification_record_id"]
    assert context.selected_batch.key == "dependent"
    assert context.planning_horizon == 2 and context.remaining_horizons == 1
    assert context.selected_batch.depends_on == ["base"]
    assert context.horizon_verification_record_id == "verification-d0a27033965ee01f57e3cf99"
    node = node_payload_view(projection, fixture["successor_node_id"])
    assert node is not None
    prompt = render_graph_node_prompt(
        GraphDispatchContext(
            run_id=fixture["source_run_id"],
            node_id=fixture["successor_node_id"],
            node_kind="planner",
            node_role="planner",
            node_payload=node,
            requirements=[],
            worktree_path=str(tmp_path),
            lease_id="proof-lease",
            lease_generation=1,
            execution_id="proof-execution",
            base_snapshot_id="proof-base",
            dispatch_event_id="proof-dispatch",
            graph_projection=projection,
        )
    )
    references = context.protected_question_context()["source_references"]
    assert references["plan_record_id"] == fixture["amended_plan_record_id"]
    assert (
        references["plan_verification_record_id"] == fixture["amended_plan_verification_record_id"]
    )
    assert "dependent" in prompt and "dependent-ok" in prompt
    assert dict(input_bindings_view(projection)[fixture["successor_node_id"]])


def test_corrective_successor_patch_rejects_stale_plan(
    rework: tuple[GraphProjection, DecisionCompilation],
) -> None:
    fixture = _fixture()
    projection, compiled = rework
    ops = json.loads(json.dumps(list(compiled.ops)))
    wrong_id = fixture["initial_plan_record_id"]
    record = output_record_payloads_view(projection)[wrong_id]
    edge = next(
        op
        for op in ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == fixture["successor_node_id"]
        and op["to_port"] == "semantic_artifact"
    )
    edge["from_node_id"] = record.producer_node_id
    edge["accepted_record_selector"]["record_id"] = wrong_id
    events = _submit(projection, compiled.patch_id, ops)
    assert any(event.event_type == "graph_patch_rejected" for event in events), events
    assert not any(event.event_type == "graph_patch_accepted" for event in events)


def _distinct_requirement_events() -> list[EventEnvelope]:
    """A scripted variant gives the next batch a distinct real requirement record."""
    events = _events()[:351]
    additions = []
    for event in events[6:8]:
        raw = event.model_dump(mode="json")
        raw["event_id"] += "-dependent-requirement"
        raw["payload"] = json.loads(
            json.dumps(raw["payload"])
            .replace("requirement-dynamic-feature-acceptance", "requirement-dependent-acceptance")
            .replace("dynamic_feature_acceptance", "dependent_acceptance")
        )
        additions.append(EventEnvelope.model_validate(raw))
    expanded = [*events[:8], *additions, *events[8:]]

    def move_positions(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {field: move_positions(item, field) for field, item in value.items()}
        if isinstance(value, list):
            return [move_positions(item, key) for item in value]
        if key.endswith("_position") and type(value) is int and value > 8:
            return value + 2
        return value

    result = []
    for index, event in enumerate(expanded, 1):
        payload = move_positions(event.payload)
        if (
            event.event_type == "output_record_accepted"
            and payload.get("record_type") == "semantic_artifact"
            and payload.get("value", {}).get("semantic_role") == "implementation_plan"
        ):
            value = payload["value"]
            value["requirement_ids"].append("dependent_acceptance")
            value["source_record_ids"].append("requirement-dependent-acceptance")
            value["content"]["batches"][1]["requirements"] = ["r2"]
        result.append(event.model_copy(update={"position": index, "payload": payload}))
    return result


def test_corrective_successor_binds_distinct_next_requirement_record() -> None:
    fixture = _fixture()
    ops = _rework(_distinct_requirement_events())[1].ops
    edge = next(
        op
        for op in ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == fixture["successor_node_id"]
        and op["to_port"] == "requirement_1"
    )
    assert edge["accepted_record_selector"]["record_id"] == "requirement-dependent-acceptance"
    assert edge["from_node_id"] == "requirement-dependent-acceptance"
    current = next(
        op
        for op in ops
        if op.get("op") == "create_edge"
        and op["to_node_id"].startswith("worker-corrective")
        and op["to_port"] == "requirement_1"
    )
    assert (
        current["accepted_record_selector"]["record_id"] == "requirement-dynamic-feature-acceptance"
    )
