"""Production packets separate rejected proposals from verified-plan authority."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import (
    CORRECTION_DECISION_SCHEMA_VERSION,
    EventEnvelope,
    FakeClock,
    GraphProjection,
    SequentialIdGenerator,
    accepted_declared_batch_ids,
    build_projection,
    compile_correction_decision,
    compile_discovery_brief,
    compile_verification_decision,
    decision_answer_schema_for_node,
    node_payload_view,
    output_record_payloads_view,
    reduce_event,
    resolve_correction_decision_context,
    resolve_verification_decision_context,
)
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphEventStore,
    render_graph_node_prompt,
)
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.graph_runtime.prompts import _bounded_decision_json
from orchestrator.runners import validate_submission_arguments
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.test_rejected_plan_correction_decision import _rejected_amendment_events
from tests.unit.test_initial_planning_decision import _initial_context, _discovery_context


pytestmark = pytest.mark.graph_qualification
_FIXTURE = Path(__file__).parents[1] / "fixtures/graph/plan_stage_99201db3.json"


def _incident() -> dict[str, Any]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
async def incident_projection(tmp_path_factory: pytest.TempPathFactory):
    fixture = _incident()
    engine = create_engine(tmp_path_factory.mktemp("plan-stage") / "incident.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await GraphEventStore(session).append_events(
            fixture["source_run_id"],
            0,
            [EventEnvelope.model_validate(item) for item in fixture["events"]],
        )
        await session.commit()
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    yield await controller.read_projection(fixture["source_run_id"])
    await engine.dispose()


def _context(projection: GraphProjection, *, correction: bool = False) -> GraphDispatchContext:
    fixture = _incident()
    events = [EventEnvelope.model_validate(item) for item in fixture["events"]]
    node_id = fixture["gap_node_id" if correction else "plan_verifier_node_id"]
    node = node_payload_view(projection, node_id)
    assert node is not None
    return GraphDispatchContext(
        run_id=fixture["source_run_id"],
        node_id=node_id,
        node_kind=node["kind"],
        node_role=node["role"],
        node_payload=node,
        requirements=[],
        worktree_path="/tmp/plan-contract-worktree",
        lease_id="contract-lease",
        lease_generation=1,
        execution_id="contract-execution",
        base_snapshot_id="contract-base",
        dispatch_event_id="contract-dispatch",
        graph_projection=projection,
        graph_events=events,
    )


def _packet(context: GraphDispatchContext) -> dict[str, Any]:
    prompt = render_graph_node_prompt(context)
    marker = (
        "Verification decision packet:\n"
        if context.node_kind == "verifier"
        else "Decision packet:\n"
    )
    return json.JSONDecoder().raw_decode(prompt.split(marker, maxsplit=1)[1])[0]


def _replacement(context: GraphDispatchContext) -> dict[str, Any]:
    resolved = resolve_correction_decision_context(context.graph_projection, context.node_id)
    plan = resolved.plan.model_dump(mode="json", exclude_none=True)
    plan["summary"] = "Correct the rejected proposal before independent acceptance."
    plan["batches"][0]["scope"] = ["single.txt"]
    return {
        "disposition": "replace_plan",
        "reason": "Clarify the baseline is an implementation precondition, preserving the requirements.",
        "plan": plan,
    }


def test_typed_plan_verifier_receives_stage_judgment_in_required_packet(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection)
    packet = _packet(context)
    policy = packet["bound_evidence"]["judgment_policy"]
    assert policy["assessment_subject"] == "proposed_implementation_plan"
    assert policy["implementation_results_required"] is False
    assert policy["planned_preconditions_are_not_completed_evidence"] is True
    assert "explicit discovery question" in policy["discovery_fact_rule"]
    assert "baseline" in policy["precondition_rule"]
    assert "missing" in policy["reject_when"]
    assert "unsafe" in policy["reject_when"]
    assert "plan" in packet["question"].lower()
    assert all(
        item["text"].startswith("The proposed plan must address:")
        for item in packet["bound_evidence"]["obligations"]
        if item["source_field"] == "value.text"
    )
    packet["bound_evidence"]["bound_records"] = {"optional_background": "x" * 40_000}
    bounded = json.loads(
        _bounded_decision_json(packet, max_chars=36_000, family="verification_decision")
    )
    assert bounded["bound_evidence"]["judgment_policy"] == policy


def test_initial_and_discovery_packets_distinguish_required_facts_from_future_preconditions() -> (
    None
):
    initial_packet = _packet(_initial_context())
    policy = initial_packet["bound_evidence"]["planning_stage_policy"]
    assert policy["selected_questions_become_plan_acceptance_obligations"] is True
    assert "needed to decide" in policy["question_selection_rule"]
    assert "implementation steps" in policy["implementation_precondition_rule"]
    discovery_prompt = render_graph_node_prompt(_discovery_context())
    contract = json.JSONDecoder().raw_decode(
        discovery_prompt.split("work_contract: ", maxsplit=1)[1]
    )[0]
    discovery_policy = contract["planning_stage_policy"]
    assert contract["discovery_obligations"] == contract["acceptance"]
    assert "record" in discovery_policy["discovery_fact_rule"]
    assert "does not answer" in discovery_policy["discovery_fact_rule"]
    assert discovery_policy["implementation_results_required"] is False


def test_fully_specified_brief_allows_no_invented_discovery_questions() -> None:
    context = _initial_context()
    answer = {
        "questions": [],
        "rationale": "The supplied specification fully determines the bounded work; no unknown fact blocks planning.",
        "paths_to_inspect": ["docs/spec.md"],
    }
    contract = _submission_contract(context)
    assert contract is not None
    validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    compiled = compile_discovery_brief(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="fully-specified-brief",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert compiled.decision_record.value.answer["questions"] == []
    created = [op["node"] for op in compiled.ops if op["op"] == "create_node"]
    discovery = next(node for node in created if node.get("semantic_stage") == "discovery")
    verifier = next(node for node in created if node.get("semantic_stage") == "plan_verification")
    assert discovery["acceptance"]
    assert verifier["acceptance"]
    assert not any(
        "resolves discovery question" in obligation for obligation in discovery["acceptance"]
    )
    assert not any(node.get("access_mode") == "write" for node in created)


def test_explicit_current_fact_discovery_question_still_blocks_plan_acceptance(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection)
    resolved = resolve_verification_decision_context(incident_projection, context.node_id)
    failed_obligation = next(
        obligation
        for obligation in resolved.obligation_table
        if obligation.source_field == "acceptance"
        and "current tracked and untracked state" in obligation.text
    )
    answer = {
        "findings": [
            {
                "obligation": obligation.alias,
                "grade": "F" if obligation.alias == failed_obligation.alias else "A",
                "reason": "A future baseline inspection does not answer the explicit current-state discovery question."
                if obligation.alias == failed_obligation.alias
                else "The proposed work covers this obligation.",
                "evidence": ["e1"],
            }
            for obligation in resolved.obligation_table
        ]
    }
    compiled = compile_verification_decision(
        incident_projection,
        node_id=context.node_id,
        decision_request_id="unresolved-discovery-fact",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert compiled.verification_record is not None
    assert compiled.verification_record.outcome == "failed"
    assert compiled.verification_record.value.grades[0].grade == "A"


def test_initial_replacement_schema_choices_compiler_and_receipt_agree(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection, correction=True)
    packet = _packet(context)
    assert packet["bound_evidence"]["correction_phase"] == "initial_plan"
    assert packet["available_choices"] == ["replace_plan", "escalate"]
    assert packet["bound_evidence"]["plan"]["batches"][0]["key"] == "single"
    assert packet["bound_evidence"]["accepted_baseline"]["plan_record_id"] is None
    assert packet["bound_evidence"]["requirements"][0]["alias"] == "r1"
    assert (
        packet["bound_evidence"]["failure_evidence"]["verification_report"]["value"]["grades"][0][
            "grade"
        ]
        == "B"
    )
    answer = _replacement(context)
    contract = _submission_contract(context)
    assert contract is not None
    validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    schema_id, version, schema_hash, schema = decision_answer_schema_for_node(
        context.graph_projection, context.node_id
    )
    assert version == CORRECTION_DECISION_SCHEMA_VERSION
    contextual = json.loads(json.dumps(schema))
    offered_aliases = [row["alias"] for row in packet["bound_evidence"]["requirements"]]
    contextual["$defs"]["Batch"]["properties"]["requirements"]["items"]["enum"] = offered_aliases
    assert packet["answer_schema"] == contextual
    assert contract.outputs[0].content_json_schema == contextual
    assert "enum" not in schema["$defs"]["Batch"]["properties"]["requirements"]["items"]
    assert (
        schema_hash
        == "sha256:"
        + hashlib.sha256(
            json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )
    compiled = compile_correction_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="initial-replacement-contract",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    record = compiled.decision_record.value
    assert (record.answer_schema_id, record.answer_schema_version, record.answer_schema_sha256) == (
        schema_id,
        version,
        schema_hash,
    )
    replacement = compiled.semantic_records[0]
    assert replacement.value.content["batches"][0]["key"] == "single"
    created = [op["node"] for op in compiled.ops if op["op"] == "create_node"]
    assert any(node["kind"] == "verifier" for node in created)
    assert not any(node["kind"] == "worker" for node in created)


def test_initial_replacement_reverification_preserves_selected_discovery_obligations(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection, correction=True)
    source_verifier = _context(incident_projection).node_payload
    compiled = compile_correction_decision(
        incident_projection,
        node_id=context.node_id,
        decision_request_id="preserve-selected-discovery-obligations",
        base_graph_position=context.graph_position,
        answer=_replacement(context),
    )
    verifier = next(
        op["node"]
        for op in compiled.ops
        if op["op"] == "create_node" and op["node"]["kind"] == "verifier"
    )
    assert all(obligation in verifier["acceptance"] for obligation in source_verifier["acceptance"])
    assert all(obligation in verifier["rubric"] for obligation in source_verifier["rubric"])


def test_initial_replacement_can_correct_rejected_structure_without_accepted_authority(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection, correction=True)
    answer = _replacement(context)
    answer["plan"]["batches"][0]["key"] = "corrected-proposal"
    answer["plan"]["batches"][0]["checks"] = [
        {"name": "corrected validation", "command_definition": {"argv": ["true"]}}
    ]
    compiled = compile_correction_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="initial-structure-correction",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert compiled.semantic_records[0].value.content["batches"][0]["key"] == "corrected-proposal"
    verifier = next(
        op["node"]
        for op in compiled.ops
        if op["op"] == "create_node" and op["node"]["kind"] == "verifier"
    )
    assert "accepted batch" not in " ".join(verifier["acceptance"])


def test_plan_stage_preserves_grade_threshold_and_failed_independent_findings(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    assert resolved.obligation_table[0].minimum_grade == "A"
    answer = {
        "findings": [
            {
                "obligation": obligation.alias,
                "grade": "B" if index == 0 else "A",
                "reason": "The plan omits a required safe implementation step."
                if index == 0
                else "Covered by plan.",
                "evidence": ["e1"],
            }
            for index, obligation in enumerate(resolved.obligation_table)
        ]
    }
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="unsafe-plan-fails",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert compiled.verification_record is not None
    assert compiled.verification_record.outcome == "failed"


@pytest.mark.parametrize(
    "mutation", ["unknown_requirement", "missing_requirement", "too_many_batches"]
)
def test_initial_replacement_preserves_frozen_requirement_and_horizon_bounds(
    mutation: str, incident_projection: GraphProjection
) -> None:
    context = _context(incident_projection, correction=True)
    answer = deepcopy(_replacement(context))
    if mutation == "unknown_requirement":
        answer["plan"]["batches"][0]["requirements"] = ["r999"]
    elif mutation == "missing_requirement":
        answer["plan"]["batches"][0]["requirements"] = ["r2"]
    else:
        batch = answer["plan"]["batches"][0]
        answer["plan"]["batches"] = [{**batch, "key": f"batch-{i}"} for i in range(9)]
    with pytest.raises(ValueError):
        compile_correction_decision(
            context.graph_projection,
            node_id=context.node_id,
            decision_request_id=f"invalid-initial-replacement-{mutation}",
            base_graph_position=context.graph_position,
            answer=answer,
        )


def test_initial_replacement_is_refused_after_effectful_authorization(
    incident_projection: GraphProjection,
) -> None:
    projection = reduce_event(
        incident_projection,
        graph_event(
            "node_created",
            {
                "node_id": "effectful-worker",
                "kind": "worker",
                "role": "builder",
                "access_mode": "write",
                "semantic_stage": "effectful_batch",
            },
            position=999,
        ),
    )
    context = _context(projection, correction=True)
    with pytest.raises(ValueError, match="after effectful work"):
        resolve_correction_decision_context(projection, context.node_id)


def test_verified_amendment_schema_and_compiler_refuse_full_replacement(
    incident_projection: GraphProjection,
) -> None:
    events, gap_id, _ = _rejected_amendment_events()
    projection = build_projection(events)
    node = node_payload_view(projection, gap_id)
    assert node is not None
    context = replace(
        _context(incident_projection, correction=True),
        node_id=gap_id,
        node_payload=node,
        graph_projection=projection,
        graph_events=events,
    )
    resolved = resolve_correction_decision_context(projection, gap_id)
    assert resolved.phase == "plan_amendment"
    packet = _packet(context)
    assert packet["available_choices"] == ["plan_revision", "escalate"]
    assert packet["bound_evidence"]["revision_policy"]["omit_existing_list_entries"] is True
    assert packet["bound_evidence"]["revision_policy"]["refinable_batch_keys"] == ["api"]
    contract = _submission_contract(context)
    assert contract is not None
    answer = {
        "disposition": "replace_plan",
        "reason": "Discard accepted authority.",
        "plan": resolved.plan.model_dump(mode="json"),
    }
    with pytest.raises(ValueError):
        validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    with pytest.raises(ValueError, match="permits only|unavailable after"):
        compile_correction_decision(
            projection,
            node_id=gap_id,
            decision_request_id="cannot-replace-accepted-plan",
            base_graph_position=999,
            answer=answer,
        )


def test_initial_replacement_refuses_an_independently_accepted_plan_outside_rejected_lineage(
    incident_projection: GraphProjection,
) -> None:
    context = _context(incident_projection, correction=True)
    resolved = resolve_correction_decision_context(incident_projection, context.node_id)
    records = output_record_payloads_view(incident_projection)
    plan = records[resolved.plan_record_id].model_dump(mode="json", exclude_none=True)
    plan.update(record_id="other-verified-plan", graph_position=999)
    report = resolved.failure_report.model_dump(mode="json", exclude_none=True)
    report.update(
        record_id="other-plan-passed",
        producer_node_id="other-plan-verifier",
        candidate_id="other-verified-plan",
        candidate_record_id="other-verified-plan",
        candidate_record_ids=["other-verified-plan"],
        evaluated_record_ids=["other-verified-plan"],
        outcome="passed",
        value={"outcome": "passed", "grades": []},
        graph_position=1002,
    )
    events = [
        graph_event("output_record_accepted", plan, position=999),
        graph_event(
            "node_created",
            {
                "node_id": "other-plan-verifier",
                "kind": "verifier",
                "role": "verifier",
                "semantic_stage": "plan_verification",
            },
            position=1000,
        ),
        graph_event(
            "input_bound",
            {
                "to_node_id": "other-plan-verifier",
                "to_port": "semantic_artifact",
                "record_ids": ["other-verified-plan"],
                "bound_at_position": 1001,
                "record_bound_positions": {"other-verified-plan": 999},
            },
            position=1001,
        ),
        graph_event("output_record_accepted", report, position=1002),
    ]
    projection = incident_projection
    for event in events:
        projection = reduce_event(projection, event)
    with pytest.raises(ValueError, match="no independently accepted plan"):
        resolve_correction_decision_context(projection, context.node_id)


@pytest.mark.parametrize("original_passed", [False, True])
def test_superseded_initial_proposals_do_not_override_effective_batch_obligations(
    incident_projection: GraphProjection, original_passed: bool
) -> None:
    context = _context(incident_projection, correction=True)
    resolved = resolve_correction_decision_context(incident_projection, context.node_id)
    answer = _replacement(context)
    answer["plan"]["batches"][0]["key"] = "corrected-proposal"
    compiled = compile_correction_decision(
        incident_projection,
        node_id=context.node_id,
        decision_request_id="effective-initial-proposal",
        base_graph_position=999,
        answer=answer,
    )
    record = compiled.semantic_records[0]
    verifier = next(
        op["node"]
        for op in compiled.ops
        if op["op"] == "create_node" and op["node"]["kind"] == "verifier"
    )
    edge = next(
        op
        for op in compiled.ops
        if op["op"] == "create_edge"
        and op["to_node_id"] == verifier["node_id"]
        and op["to_port"] == "semantic_artifact"
    )
    projection = incident_projection
    events = [
        graph_event("node_created", verifier, position=1000),
        graph_event(
            "edge_created",
            {key: value for key, value in edge.items() if key != "op"},
            position=1001,
        ),
        graph_event(
            "output_record_accepted",
            {**record.model_dump(mode="json"), "graph_position": 1002},
            position=1002,
        ),
        graph_event(
            "input_bound",
            {
                "edge_id": edge["edge_id"],
                "to_node_id": verifier["node_id"],
                "to_port": "semantic_artifact",
                "record_ids": [record.record_id],
                "bound_at_position": 1003,
                "record_bound_positions": {record.record_id: 1002},
            },
            position=1003,
        ),
    ]
    if original_passed:
        report = resolved.failure_report.model_dump(mode="json", exclude_none=True)
        report.update(
            record_id="original-plan-passed",
            outcome="passed",
            value={"outcome": "passed", "grades": []},
            graph_position=1004,
        )
        events.append(graph_event("output_record_accepted", report, position=1004))
    for event in events:
        projection = reduce_event(projection, event)
    assert accepted_declared_batch_ids(projection) == (
        {"single", "corrected-proposal"} if original_passed else {"corrected-proposal"}
    )
