"""Lossless native prefixes reproduce missing predecessor proof and packet overflow."""

import gzip
import hashlib
import json
from copy import deepcopy
from functools import cache
from pathlib import Path

import pytest

from orchestrator.graph import (
    EventEnvelope,
    compile_verification_decision,
    node_payload_view,
    resolve_correction_decision_context,
    resolve_verification_decision_context,
    DecisionContractResolutionError,
)
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt
from orchestrator.graph_runtime.prompts import _bounded_decision_json, _decision_packet
from orchestrator.graph_runtime.prompts import _canonical_record_display, _verification_fact_display
from orchestrator.graph_runtime.prompts import _hydrated_cited_records
from orchestrator.graph_runtime.store import _projection_from_events


pytestmark = pytest.mark.graph_qualification
FIXTURES = Path(__file__).parents[1] / "fixtures" / "packet_repair"


def restore_record(display: dict) -> dict:
    record = deepcopy(display)
    mirrors = record.pop("display_mirrors", {})
    for key in mirrors.pop("record_from_value", []):
        record[key] = deepcopy(record["value"][key])
    for relation, fields in mirrors.items():
        owner, source = relation.split("_from_")
        source_record = record if source == "record" else record[source]
        for key in fields:
            record.setdefault(owner, {})[key] = deepcopy(source_record[key])
    return record


def expand_fact_references(evidence: dict) -> dict:
    sources = {
        alias: next(
            item["record_payload"].get("value")
            for item in evidence["canonical_evidence"]
            if item["record_id"] == identity
        )
        for alias, identity in evidence.get("evidence_aliases", {}).items()
    }
    sources.update({item["alias"]: item["text"] for item in evidence.get("obligations", [])})

    def expand(value):
        if isinstance(value, dict):
            if set(value) == {"literal_json"}:
                return deepcopy(value["literal_json"])
            if set(value) == {"fact_ref"}:
                alias, *tokens = value["fact_ref"].split("/")
                fact = sources[alias]
                for token in tokens:
                    key = token.replace("~1", "/").replace("~0", "~")
                    fact = fact[int(key)] if isinstance(fact, list) else fact[key]
                return deepcopy(fact)
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            return [expand(item) for item in value]
        return value

    return {
        key: value
        if key in {"canonical_evidence", "obligations", "evidence_aliases"}
        else expand(value)
        for key, value in evidence.items()
    }


@cache
def native_context(prefix: int) -> GraphDispatchContext:
    raw = json.loads(gzip.decompress((FIXTURES / f"prefix-{prefix}.json.gz").read_bytes()))
    events = [EventEnvelope.model_validate(item) for item in raw["events"]]
    projection = _projection_from_events(events)
    dispatch = next(
        item for item in reversed(events) if item.event_type == "agent_dispatch_requested"
    )
    node_id = dispatch.payload["node_id"]
    node = node_payload_view(projection, node_id) or {}
    return GraphDispatchContext(
        run_id=raw["source_run_id"],
        node_id=node_id,
        node_kind=node["kind"],
        node_role=node["role"],
        node_payload=node,
        requirements=[],
        worktree_path="/tmp/unused-native-replay",
        lease_id=dispatch.payload["lease_id"],
        lease_generation=dispatch.payload["generation"],
        execution_id=dispatch.payload["execution_id"],
        base_snapshot_id="routine-snapshot",
        dispatch_event_id=dispatch.event_id,
        graph_projection=projection,
        graph_events=events,
    )


def test_exact_failed_correction_packet_fits_without_losing_judgment_facts() -> None:
    context = native_context(437)
    canonical = resolve_correction_decision_context(context.graph_projection, context.node_id)
    packet = _decision_packet(context)
    rendered = _bounded_decision_json(packet, max_chars=36_000, family="correction_decision")
    assert len(rendered) <= 36_000
    evidence = json.loads(rendered)["bound_evidence"]
    assert evidence["failure_evidence"]["verification_report"][
        "value"
    ] == canonical.failure_report.value.model_dump(mode="json")
    assert (
        evidence["failure_evidence"]["verification_judgment"]["value"]["content"]
        == canonical.failure_judgment.value.model_dump(mode="json")["content"]
    )
    assert evidence["plan"] == canonical.plan.model_dump(mode="json")
    selected = evidence["selected_batch"]
    assert evidence["plan"]["batches"][selected["index"]] == canonical.selected_batch.model_dump(
        mode="json"
    )
    assert selected["key"] == canonical.selected_batch.key
    assert len(render_graph_node_prompt(context)) <= 60_000


def test_record_mirrors_preserve_json_types_unique_fields_and_array_order() -> None:
    raw = {
        "value": {"citations": ["a", "b"], "typed": {"nested": [True, 1, 1.0]}},
        "citations": ["a", "b"],
        "provenance": {"citations": ["a", "b"], "unique": {"mode": True}},
        "evidence": {
            "citations": ["b", "a"],
            "typed": {"nested": [1, 1.0, True]},
            "unique": {"mode": True},
        },
        "payload": {"typed": {"nested": [1.0, True, 1]}, "other": ["unique"]},
    }
    before = json.dumps(raw, sort_keys=True)
    display = _canonical_record_display(raw)
    assert display["value"] is raw["value"]
    assert display["evidence"]["typed"] == raw["evidence"]["typed"]
    assert display["display_mirrors"]["evidence_from_provenance"] == ["unique"]
    assert display["payload"] == raw["payload"]
    assert json.dumps(restore_record(display), sort_keys=True) == before
    assert json.dumps(raw, sort_keys=True) == before


def test_fact_references_preserve_pointer_keys_types_order_and_literal_objects() -> None:
    repeated = {"~/key": ["long canonical fact " * 8, {"types": [True, 1, 1.0]}]}
    evidence = {
        "evidence_aliases": {"e1": "record-one"},
        "canonical_evidence": [{"record_id": "record-one", "record_payload": {"value": repeated}}],
        "obligations": [{"alias": "o1", "text": "literal normative obligation " * 4}],
        "receipt": {"literal": repeated["~/key"][0], "nested": repeated},
        "unique": {"types": [1.0, True, 1], "ordered": ["b", "a"]},
        "literal_ref": {"fact_ref": "e1/~/not-a-reference"},
        "literal_escape": {"literal_json": {"fact_ref": "e1"}},
    }
    before = json.dumps(evidence, sort_keys=True)
    displayed = _verification_fact_display(evidence)
    assert displayed["canonical_evidence"] is evidence["canonical_evidence"]
    assert displayed["obligations"] is evidence["obligations"]
    assert displayed["receipt"]["literal"] == {"fact_ref": "e1/~0~1key/0"}
    assert json.dumps(expand_fact_references(displayed), sort_keys=True) == before
    assert json.dumps(evidence, sort_keys=True) == before


def test_exact_final_audit_packet_fits_with_complete_canonical_record_values() -> None:
    context = native_context(458)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    packet = _decision_packet(context)
    rendered = _bounded_decision_json(packet, max_chars=36_000, family="verification_decision")
    assert len(rendered) <= 36_000
    evidence = expand_fact_references(json.loads(rendered)["bound_evidence"])
    protected = resolved.protected_question_context()
    for key in (
        "obligations",
        "mandatory_check_receipts",
        "candidate_inspections",
        "protocol_history",
        "execution_boundaries",
        "judgment_policy",
    ):
        assert evidence[key] == protected[key]
    assert len(evidence["canonical_evidence"]) == 7
    assert len(render_graph_node_prompt(context)) <= 60_000


@pytest.mark.parametrize("prefix", [407, 458])
def test_verifier_display_reconstructs_every_original_record_and_protected_fact(
    prefix: int,
) -> None:
    context = native_context(prefix)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    original = resolved.protected_question_context()
    before = json.dumps(original, sort_keys=True)
    packet = _decision_packet(context)
    rendered = _bounded_decision_json(packet, max_chars=36_000, family="verification_decision")
    restored = expand_fact_references(json.loads(rendered)["bound_evidence"])
    for key in (
        "semantic_stage",
        "judgment_policy",
        "batch_assessment",
        "candidate_record_ids",
        "candidate_inspections",
        "protocol_history",
        "feature_specification",
        "obligations",
        "mandatory_check_receipts",
        "evidence_aliases",
        "execution_boundaries",
        "unavailable_evidence",
    ):
        assert json.dumps(restored[key], sort_keys=True) == json.dumps(
            original[key], sort_keys=True
        )
    records = [
        item
        for item in restored["canonical_evidence"]
        if "predecessor_batch_reference" not in item
        and "mandatory_check_receipt_reference" not in item
    ]
    originals = _hydrated_cited_records(
        context.graph_projection, [item["record_id"] for item in records]
    )
    for display, source in zip(records, originals, strict=True):
        expected = source["record_payload"]
        if expected.get("record_type") == "candidate":
            expected["value"] = {
                key: value
                for key, value in expected["value"].items()
                if key in {"file_state_record_id", "file_state_record_ids"}
            }
        assert json.dumps(restore_record(display["record_payload"]), sort_keys=True) == json.dumps(
            expected, sort_keys=True
        )
    assert json.dumps(resolved.protected_question_context(), sort_keys=True) == before


def test_correction_display_reconstructs_original_failure_records_and_hashes() -> None:
    context = native_context(437)
    resolved = resolve_correction_decision_context(context.graph_projection, context.node_id)
    evidence = _decision_packet(context)["bound_evidence"]["failure_evidence"]
    for label, original in (
        ("verification_report", resolved.failure_report),
        ("verification_judgment", resolved.failure_judgment),
    ):
        display = evidence[label]
        flattened = {
            **display["envelope"],
            **{
                key: display[key]
                for key in ("record_id", "producer_node_id", "graph_position", "value")
            },
        }
        restored = restore_record(flattened)
        assert json.dumps(restored, sort_keys=True) == json.dumps(
            original.model_dump(mode="json", exclude_none=True), sort_keys=True
        )
        encoded = json.dumps(restored, sort_keys=True, separators=(",", ":")).encode()
        assert display["record_sha256"] == "sha256:" + hashlib.sha256(encoded).hexdigest()


def test_native_dependent_verifier_can_cite_exact_predecessor_check_and_report() -> None:
    context = native_context(407)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    expected = {
        "check-exec-3edeaac9cdc1416b993ada31029c5ad7",
        "verification-889b956fbac35208ad27f69f",
    }
    aliases = {
        alias: identity
        for alias, identity in resolved.evidence_aliases.object_items()
        if identity in expected
    }
    assert set(aliases.values()) == expected
    evidence = _decision_packet(context)["bound_evidence"]
    predecessor = evidence["predecessor_batches"][0]
    assert predecessor["report_position"] == 249
    assert predecessor["verification_passed_position"] == 250
    assert predecessor["mandatory_check_receipts"][0]["record_id"] in expected
    assert predecessor["check_positions"] == [228]
    assert predecessor["current_baseline_position"] == 355
    answer = {
        "findings": [
            {
                "obligation": item.alias,
                "grade": "A",
                "reason": "Exact causal predecessor proof.",
                "evidence": list(aliases),
            }
            for item in resolved.obligation_table
        ]
    }
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="native-predecessor-proof",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert expected <= set(compiled.verification_record.evaluated_record_ids)
    assert expected <= set(compiled.read_set)
    rendered = _bounded_decision_json(
        _decision_packet(context), max_chars=36_000, family="verification_decision"
    )
    assert json.loads(rendered)["bound_evidence"]["predecessor_batches"][0] == predecessor


@pytest.mark.parametrize(
    "defect",
    [
        "failed_report",
        "foreign_candidate",
        "foreign_plan",
        "missing_check",
        "late_report",
        "late_binding",
        "missing_pass",
    ],
)
def test_predecessor_aliases_refuse_foreign_failed_missing_or_late_evidence(defect: str) -> None:
    context = native_context(407)
    report_id = "verification-889b956fbac35208ad27f69f"
    check_id = "check-exec-3edeaac9cdc1416b993ada31029c5ad7"
    changed = []
    for event in context.graph_events:
        payload = deepcopy(event.payload)
        if payload.get("record_id") == report_id and event.event_type == "output_record_accepted":
            if defect == "failed_report":
                payload["outcome"] = payload["value"]["outcome"] = "failed"
            elif defect == "foreign_candidate":
                payload["candidate_id"] = payload["candidate_record_id"] = "candidate-dependent"
                payload["candidate_record_ids"] = ["candidate-dependent"]
            elif defect == "missing_check":
                payload["evaluated_record_ids"] = [
                    identity for identity in payload["evaluated_record_ids"] if identity != check_id
                ]
            elif defect == "late_report":
                payload["graph_position"] = 356
        if event.event_type == "input_bound":
            if defect == "late_binding" and payload.get("to_port") == "dependency_verification_1":
                payload["bound_at_position"] = 356
            if (
                defect == "foreign_plan"
                and payload.get("to_port") == "semantic_artifact"
                and payload.get("to_node_id", "").startswith("worker-batch-decision-18365")
            ):
                payload["record_ids"] = [
                    "semantic-artifact-exec-8553d8c33c7148f785130638460fb007-semantic_artifact"
                ]
        if defect == "missing_pass" and event.position == 250:
            continue
        changed.append(
            event.model_copy(
                update={
                    "payload": payload,
                    "position": 356
                    if defect == "late_report" and event.position == 249
                    else event.position,
                }
            )
        )
    try:
        projection = _projection_from_events(changed)
        resolved = resolve_verification_decision_context(projection, context.node_id)
    except (DecisionContractResolutionError, ValueError):
        return
    assert not {report_id, check_id}.intersection(resolved.evidence_aliases.values())
    assert resolved.unavailable_evidence
