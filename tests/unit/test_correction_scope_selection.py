"""Bound corrective selection to semantic scope entries without treating them as paths."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.graph import (
    DecisionAnswerRecord,
    callback_payload_identity,
    canonical_decision_answer_hash,
    compile_correction_decision,
    decision_answer_schema_for_node,
    node_payload_view,
    projection_to_checkpoint,
    resolve_correction_decision_context,
)
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.runners import validate_submission_arguments
from tests.unit.test_gap_correction_decision import _correction_projection


pytestmark = pytest.mark.graph_qualification
_FIXTURE = Path(__file__).parents[1] / "fixtures/graph/correction_scope_2f128f26.json"


def _fixture() -> dict[str, Any]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _context(scope_items: tuple[str, ...] | None = None) -> GraphDispatchContext:
    projection = _correction_projection(
        scope_items=scope_items if scope_items is not None else tuple(_fixture()["scope_items"])
    )
    node = node_payload_view(projection, "planner-plan")
    assert node is not None
    return GraphDispatchContext(
        run_id="correction-scope-selection",
        node_id="planner-plan",
        node_kind="planner",
        node_role="gap_planner",
        node_payload=node,
        requirements=[],
        worktree_path="/tmp/correction-scope-selection",
        lease_id="scope-lease",
        lease_generation=1,
        execution_id="scope-execution",
        base_snapshot_id="scope-base",
        dispatch_event_id="scope-dispatch",
        graph_projection=projection,
        graph_events=[],
    )


def _answer() -> dict[str, Any]:
    return {
        "disposition": "corrective_work",
        "diagnosis": "The accepted candidate lacks the required preservation comparison.",
        "remedy": "Repair the accepted batch within its unchanged constraints.",
        "scope_items_to_repair": ["s2", "s3"],
        "evidence": ["e1"],
    }


@pytest.mark.parametrize("rejection_index", [0, 1])
def test_generated_contract_rejects_retained_unbounded_focus_answers(rejection_index: int) -> None:
    context = _context()
    contract = _submission_contract(context)
    assert contract is not None
    request = _fixture()["historical_rejections"][rejection_index]["request"]
    with pytest.raises(ValueError):
        validate_submission_arguments(contract, request)


def test_generated_schema_and_compiler_accept_only_supplied_scope_item_selectors() -> None:
    context = _context()
    contract = _submission_contract(context)
    assert contract is not None
    answer = _answer()
    validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    schema_id, version, schema_hash, schema = decision_answer_schema_for_node(
        context.graph_projection, context.node_id
    )
    assert version == 3
    selector = schema["$defs"]["CorrectiveWorkDecision"]["properties"]["scope_items_to_repair"]
    assert selector["items"]["enum"] == ["s1", "s2", "s3"]
    assert selector["uniqueItems"] is True
    assert (
        schema_hash
        == "sha256:"
        + hashlib.sha256(
            json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )
    before = projection_to_checkpoint(context.graph_projection, position=999)
    baseline = resolve_correction_decision_context(context.graph_projection, context.node_id)
    compiled = compile_correction_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="semantic-scope-selection",
        base_graph_position=999,
        answer=answer,
    )
    assert projection_to_checkpoint(context.graph_projection, position=999) == before
    # A revision of a bound requirement must refuse this answer before staging.
    assert "REQ-1" in compiled.read_set
    assert baseline.selected_batch is not None
    assert baseline.selected_batch.scope == _fixture()["scope_items"]
    worker = next(
        op["node"]
        for op in compiled.ops
        if op["op"] == "create_node" and op["node"]["kind"] == "worker"
    )
    assert all(item in worker["objective"] for item in _fixture()["scope_items"][1:])
    assert worker["acceptance"] == baseline.selected_batch.acceptance
    receipt = compiled.decision_record.value
    assert (
        receipt.answer_schema_id,
        receipt.answer_schema_version,
        receipt.answer_schema_sha256,
    ) == (
        schema_id,
        version,
        schema_hash,
    )
    assert receipt.answer["scope_items_to_repair"] == ["s2", "s3"]


def test_correction_packet_preserves_scope_meaning_and_exposes_exact_choices() -> None:
    context = _context()
    prompt = render_graph_node_prompt(context)
    packet = json.JSONDecoder().raw_decode(prompt.split("Decision packet:\n", maxsplit=1)[1])[0]
    evidence = packet["bound_evidence"]
    assert evidence["scope_item_choices"] == [
        {"alias": f"s{index}", "scope_item": item}
        for index, item in enumerate(_fixture()["scope_items"], 1)
    ]
    assert evidence["scope_selection_policy"]["selection_field"] == "scope_items_to_repair"
    assert "does not authorize" in evidence["scope_selection_policy"]["preservation_rule"]
    authority = resolve_correction_decision_context(context.graph_projection, context.node_id)
    assert authority.selected_batch is not None
    selected = evidence["selected_batch"]
    assert selected == {
        "plan_record_id": authority.plan_record_id,
        "key": authority.selected_batch.key,
        "index": authority.plan.batches.index(authority.selected_batch),
        "reference": "bound_evidence.plan.batches[index]",
    }
    assert evidence["plan"] == authority.plan.model_dump(mode="json")
    selected_batch = evidence["plan"]["batches"][selected["index"]]
    assert selected_batch == authority.selected_batch.model_dump(mode="json")
    assert selected_batch["scope"] == _fixture()["scope_items"]


@pytest.mark.parametrize(
    "selectors", [[], ["s4"], ["s2", "s2"], ["single.txt"], ["Repair the output."]]
)
def test_invalid_scope_item_selectors_leave_accepted_authority_unchanged(
    selectors: list[str],
) -> None:
    context = _context()
    before = projection_to_checkpoint(context.graph_projection, position=999)
    answer = {**_answer(), "scope_items_to_repair": selectors}
    contract = _submission_contract(context)
    assert contract is not None
    with pytest.raises(ValueError):
        validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    with pytest.raises(ValueError):
        compile_correction_decision(
            context.graph_projection,
            node_id=context.node_id,
            decision_request_id="invalid-scope-selector",
            base_graph_position=999,
            answer=answer,
        )
    assert projection_to_checkpoint(context.graph_projection, position=999) == before


def test_old_and_new_selector_fields_cannot_be_mixed() -> None:
    context = _context()
    answer = {**_answer(), "focus": [_fixture()["scope_items"][1]]}
    contract = _submission_contract(context)
    assert contract is not None
    with pytest.raises(ValueError):
        validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    with pytest.raises(ValueError):
        compile_correction_decision(
            context.graph_projection,
            node_id=context.node_id,
            decision_request_id="mixed-selector-contract",
            base_graph_position=999,
            answer=answer,
        )


def test_full_question_identity_binds_scope_meaning_when_alias_names_are_the_same() -> None:
    original = _context()
    reordered = _context(tuple(reversed(_fixture()["scope_items"])))
    assert decision_answer_schema_for_node(original.graph_projection, original.node_id) == (
        decision_answer_schema_for_node(reordered.graph_projection, reordered.node_id)
    )
    original_context = resolve_correction_decision_context(
        original.graph_projection, original.node_id
    ).protected_question_context()
    reordered_context = resolve_correction_decision_context(
        reordered.graph_projection, reordered.node_id
    ).protected_question_context()
    assert original_context["scope_item_choices"] != reordered_context["scope_item_choices"]
    assert (
        callback_payload_identity(original_context)[0]
        != callback_payload_identity(reordered_context)[0]
    )


def test_historical_v2_focus_payload_remains_readable_without_reinterpretation() -> None:
    fixture = _fixture()
    answer = fixture["historical_rejections"][0]["request"]["outputs"]["decision"]
    record = DecisionAnswerRecord.model_validate(
        {
            "record_id": "historical-v2-correction",
            "record_kind": "graph_record",
            "record_type": "decision_answer",
            "producer_node_id": "historical-gap",
            "port": "decision",
            "schema": "DecisionAnswer",
            "schema_version": 2,
            "value": {
                "interaction_contract": "decision-v1",
                "family": "correction_decision",
                "decision_request_id": "historical-request",
                "answer_schema_id": fixture["answer_schema_id"],
                "answer_schema_version": 2,
                "answer_schema_sha256": fixture["answer_schema_sha256"],
                "compiler_contract_version": 1,
                "answer_sha256": canonical_decision_answer_hash(answer),
                "answer": answer,
                "consequence_patch_id": "historical-patch",
                "bound_input_record_ids": [],
            },
        }
    )
    retained = record.model_dump(mode="json")["value"]["answer"]
    assert retained["focus"] == answer["focus"]
    assert "scope_items_to_repair" not in retained
