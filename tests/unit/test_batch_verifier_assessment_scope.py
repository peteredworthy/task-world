"""Strict scope selection and whole-candidate fallback for staged verifier questions."""

from __future__ import annotations

import json
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    DecisionContractResolutionError,
    build_projection,
    resolve_verification_decision_context,
)
from orchestrator.graph_runtime import (
    CompressedDecisionPrefix,
    GraphController,
    GraphEventStore,
    decode_decision_prefix,
)
from orchestrator.graph_runtime.store import _projection_from_events
from tests.unit.test_graph_decisions import _verification_events

pytestmark = pytest.mark.graph_qualification


@cache
def _captured_events() -> tuple[Any, ...]:
    fixture = json.loads(
        (
            Path(__file__).parents[1] / "fixtures/graph/batch_verifier_scope_ebe949d5.json"
        ).read_text()
    )
    encoded = CompressedDecisionPrefix.model_validate(fixture["lossless_prefix"])
    return decode_decision_prefix(
        encoded,
        graph_position=encoded.event_count,
        run_id=fixture["source_run_id"],
        expected_hash=encoded.decoded_sha256,
    )


async def _stored_projection(events: list[Any]):
    # Import through the same canonical store/readback boundary as the incident.
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(events[0].run_id, 0, events)
            await session.commit()
        return await GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        ).read_projection(events[0].run_id)
    finally:
        await engine.dispose()


def _verifier() -> str:
    return "verifier-batch-decision-b273f1b47a59ac1-722dbf6548136376"


@pytest.mark.parametrize(
    "field,value",
    [
        ("declared_batch_id", "dependent"),
        ("planning_horizon", 2),
        ("declared_batch_id", None),
        ("planning_horizon", None),
    ],
)
def test_partial_verifier_refuses_foreign_batch_or_horizon(field: str, value: Any) -> None:
    events = []
    for event in _captured_events()[:235]:
        payload = deepcopy(event.payload)
        if event.event_type == "node_created" and payload.get("node_id") == _verifier():
            payload[field] = value
        events.append(event.model_copy(update={"payload": payload}))
    with pytest.raises(DecisionContractResolutionError, match="foreign candidate scope"):
        resolve_verification_decision_context(_projection_from_events(events), _verifier())


def test_fixed_graph_without_accepted_plan_retains_complete_obligation_policy() -> None:
    context = resolve_verification_decision_context(
        build_projection(_verification_events()), "planner-plan"
    )
    question = context.protected_question_context()
    assert question["batch_assessment"] is None
    assert question["judgment_policy"]["assessment_subject"] == "completed_implementation_candidate"
    assert (
        "No future-batch deferral" in question["judgment_policy"]["obligation_applicability_rule"]
    )


async def test_final_audit_retains_whole_feature_question_even_with_batch_metadata() -> None:
    events = []
    for event in _captured_events()[:235]:
        payload = deepcopy(event.payload)
        if event.event_type == "node_created" and payload.get("node_id") == _verifier():
            payload["semantic_stage"] = "final_audit"
        if event.event_type == "node_created" and payload.get("kind") == "check":
            payload["semantic_stage"] = "final_acceptance"
        events.append(event.model_copy(update={"payload": payload}))
    projection = await _stored_projection(events)
    assert projection == _projection_from_events(events)
    context = resolve_verification_decision_context(projection, _verifier())
    question = context.protected_question_context()
    assert question["batch_assessment"] is None
    assert question["judgment_policy"]["assessment_subject"] == "completed_implementation_candidate"
    assert "exact required command" in question["judgment_policy"]["obligation_applicability_rule"]
    assert "How does the exact candidate satisfy each bound obligation?" == question["question"]


@pytest.mark.parametrize(
    "mutation", ["missing_plan", "foreign_plan_verifier", "missing_requirement"]
)
def test_partial_verifier_refuses_missing_or_foreign_exact_plan_authority(
    mutation: str,
) -> None:
    events = []
    worker_id = _verifier().replace("verifier-", "worker-", 1)
    for event in _captured_events()[:235]:
        payload = deepcopy(event.payload)
        if event.event_type == "edge_created":
            if (
                mutation == "missing_plan"
                and payload.get("to_node_id") == worker_id
                and payload.get("to_port") == "semantic_artifact"
            ):
                payload["to_port"] = "foreign_plan"
            if (
                mutation == "missing_requirement"
                and payload.get("to_node_id") == _verifier()
                and payload.get("to_port") == "requirement_1"
            ):
                payload["to_port"] = "foreign_requirement"
        if event.event_type == "input_bound":
            if (
                mutation == "missing_plan"
                and payload.get("to_node_id") == worker_id
                and payload.get("to_port") == "semantic_artifact"
            ):
                payload["to_port"] = "foreign_plan"
            if (
                mutation == "foreign_plan_verifier"
                and payload.get("to_node_id") == worker_id
                and payload.get("to_port") == "verification_report"
            ):
                payload["record_ids"] = ["requirement-dynamic-feature-acceptance"]
            if (
                mutation == "missing_requirement"
                and payload.get("to_node_id") == _verifier()
                and payload.get("to_port") == "requirement_1"
            ):
                payload["to_port"] = "foreign_requirement"
        events.append(event.model_copy(update={"payload": payload}))
    with pytest.raises(DecisionContractResolutionError, match="batch assessment"):
        resolve_verification_decision_context(_projection_from_events(events), _verifier())


def test_corrective_verifier_refuses_superseded_original_plan() -> None:
    events = []
    amendment_successor = "planner-successor-amendment-decision-9a60d4e957d73f0-d3e0bb9cbad0e882"
    for event in _captured_events():
        payload = deepcopy(event.payload)
        if event.event_type == "input_bound" and payload.get("to_node_id") == amendment_successor:
            if payload.get("to_port") == "semantic_artifact":
                payload["record_ids"] = [
                    "semantic-artifact-exec-68baf987419c4a478cb7f6835fd3e674-semantic_artifact"
                ]
            if payload.get("to_port") == "plan_verification_report":
                payload["record_ids"] = ["verification-1ec1af2356292e3b7b0bee44"]
        events.append(event.model_copy(update={"payload": payload}))
    with pytest.raises(DecisionContractResolutionError, match="superseded"):
        resolve_verification_decision_context(
            _projection_from_events(events),
            "verifier-corrective-decision-99c907fce649f0f-53b18596d0f1a037",
        )
