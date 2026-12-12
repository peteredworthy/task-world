"""Typed verifier packets retain the evidence needed to judge exact obligations."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from typing import Any

import pytest

from orchestrator.graph import (
    FakeClock,
    GraphCommandContext,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    compile_implementation_plan,
    compile_verification_decision,
    node_payload_view,
    resolve_verification_decision_context,
)
from orchestrator.graph_runtime import GraphDispatchContext, summarize_graph_node_prompt
from orchestrator.graph_runtime.prompts import _bounded_decision_json, _decision_packet
from tests.unit.graph_test_utils import event as graph_event
from tests.unit.test_graph_decisions import _all_a_answer, _verification_events
from tests.unit.test_initial_planning_decision import _discovery_context
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    member_delivery_payload,
    rejections,
    unit_routine,
)


pytestmark = pytest.mark.graph_qualification


def _audit_events() -> list[Any]:
    """Keep final acceptance distinct from the prior exact batch check."""
    events = []
    for item in _verification_events():
        payload = deepcopy(item.payload)
        if item.event_type == "node_created" and payload.get("node_id") == "planner-plan":
            payload["semantic_stage"] = "final_audit"
            payload["inputs"] = [
                {"port": port, "direction": "input", "schema": schema, "required": True}
                for port, schema in (
                    ("routine_snapshot", "RoutineSnapshot"),
                    ("verification_report_batch_1", "VerificationReport"),
                    ("dynamic_feature_acceptance", "CheckResult"),
                )
            ]
        if payload.get("to_node_id") == "planner-plan" and payload.get("to_port") in {
            "candidate_under_test",
            "requirement_1",
            "check_result_1",
        }:
            continue
        if payload.get("edge_id") in {
            "edge-worker-candidate-to-verifier",
            "edge-requirement-to-verifier",
            "edge-check-core-1-to-verifier",
        }:
            continue
        events.append(item.model_copy(update={"position": len(events) + 1, "payload": payload}))

    def append(kind: str, payload: dict[str, Any]) -> int:
        position = len(events) + 1
        if kind == "output_record_accepted":
            payload = {**payload, "graph_position": position}
        events.append(graph_event(kind, payload, position=position))
        return position

    batch_receipt = next(
        item.payload
        for item in events
        if item.event_type == "output_record_accepted"
        and item.payload.get("record_id") == "check-core-record-1"
    )
    append(
        "node_created",
        {
            "node_id": "check-final",
            "kind": "check",
            "role": "acceptance_gate",
            "semantic_stage": "final_acceptance",
            "command_definition": batch_receipt["value"]["command"],
        },
    )
    final_receipt = deepcopy(batch_receipt)
    final_receipt.update({"record_id": "check-final-record", "producer_node_id": "check-final"})
    final_position = append("output_record_accepted", final_receipt)
    append("node_created", {"node_id": "batch-verifier", "kind": "verifier", "role": "verifier"})
    report_position = append(
        "output_record_accepted",
        {
            "record_id": "batch-report",
            "record_kind": "verification",
            "record_type": "verification_report",
            "producer_node_id": "batch-verifier",
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": "candidate-core-record",
            "candidate_record_ids": ["candidate-core-record"],
            "file_state_record_ids": ["file-state-core-record"],
            "evaluated_record_ids": [
                "check-core-record-1",
                "candidate-core-record",
                "file-state-core-record",
            ],
            "outcome": "passed",
            "value": {"outcome": "passed", "grades": []},
        },
    )
    for source, source_port, port, record_id, record_position in (
        (
            "check-final",
            "check_result",
            "dynamic_feature_acceptance",
            "check-final-record",
            final_position,
        ),
        (
            "batch-verifier",
            "verification_report",
            "verification_report_batch_1",
            "batch-report",
            report_position,
        ),
    ):
        edge_id = f"{source}-to-audit"
        append(
            "edge_created",
            {
                "edge_id": edge_id,
                "from_node_id": source,
                "from_port": source_port,
                "to_node_id": "planner-plan",
                "to_port": port,
                "required": True,
            },
        )
        append(
            "input_bound",
            {
                "edge_id": edge_id,
                "to_node_id": "planner-plan",
                "to_port": port,
                "record_ids": [record_id],
                "record_bound_positions": {record_id: record_position},
                "bound_at_position": len(events) + 1,
            },
        )
    return events


def _verifier_context(events: list[Any]) -> GraphDispatchContext:
    projection = build_projection(events)
    return GraphDispatchContext(
        run_id="decision-run",
        node_id="planner-plan",
        node_kind="verifier",
        node_role="verifier",
        node_payload=node_payload_view(projection, "planner-plan") or {},
        requirements=[],
        worktree_path="/tmp/verification-evidence",
        lease_id="verifier-lease",
        lease_generation=1,
        execution_id="verifier-execution",
        base_snapshot_id="candidate-snapshot",
        dispatch_event_id="dispatch",
        graph_projection=projection,
        graph_events=events,
    )


def test_decision_summary_distinguishes_fact_references_from_truncation() -> None:
    context = _verifier_context(_verification_events())
    evidence = _decision_packet(context)["bound_evidence"]
    (check,) = evidence["bound_records"]["check_result_1"]
    assert '"fact_ref"' in json.dumps(check)
    summary = summarize_graph_node_prompt(context)
    assert summary["decision_evidence"]["omitted_optional_sections"] == []
    (bound,) = summary["bound_records"]["check_result_1"]
    assert bound["record_id"] == check["record_id"]
    assert bound["prompt_disposition"] == "referenced"
    assert summary["decision_evidence"]["mandatory_check_record_ids"] == [check["record_id"]]


def test_long_candidate_ids_remain_literal_selectors_in_packet_and_receipt() -> None:
    candidate = "candidate-" + "very-long-declared-key-" * 3
    context = _verifier_context(_verification_events(candidate_id=candidate))
    evidence = _decision_packet(context)["bound_evidence"]
    assert '"fact_ref"' in json.dumps(evidence)
    assert evidence["candidate_record_ids"] == [candidate]
    summary = summarize_graph_node_prompt(context)
    assert summary["decision_evidence"]["candidate_record_ids"] == [candidate]


def test_final_audit_hydrates_and_cites_same_candidate_transitive_records() -> None:
    context = _verifier_context(_audit_events())
    packet = _decision_packet(context)
    evidence = packet["bound_evidence"]
    offered_ids = set(evidence["evidence_aliases"].values())
    expected = {"candidate-core-record", "file-state-core-record", "check-core-record-1"}
    assert expected <= offered_ids
    records = {item["record_id"]: item for item in evidence["canonical_evidence"]}
    assert expected <= set(records)
    assert records["check-core-record-1"]["record_payload"]["value"]["command_text"] == "true"
    assert "summary" not in records["candidate-core-record"]["record_payload"]["value"]
    aliases = [
        alias for alias, record_id in evidence["evidence_aliases"].items() if record_id in expected
    ]
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="audit-evidence",
        base_graph_position=context.graph_position,
        answer=_all_a_answer(len(resolved.obligation_table), aliases),
    )
    assert (
        compiled.verification_record is not None
        and compiled.verification_record.outcome == "passed"
    )


def test_final_audit_resolves_distinct_logical_and_cited_record_ids() -> None:
    events = []
    for item in _audit_events():
        payload = deepcopy(item.payload)
        if payload.get("record_id") in {
            "candidate-core-record",
            "file-state-core-record",
            "check-core-record-1",
            "check-final-record",
            "batch-report",
        }:
            payload["candidate_id"] = "candidate-logical"
        events.append(item.model_copy(update={"payload": payload}))
    # Add a real accepted candidate whose immutable record ID collides with
    # the audited candidate's different logical ID.
    foreign = UnitRun(unit_routine(steps=1, checks=()), task_units=False).start()
    foreign_worker = "worker-s-01-t-01"
    assert foreign_worker in foreign.tick(base_snapshot_id="baseline")
    foreign_lease = foreign.leases.pop(foreign_worker)
    foreign_callback = member_delivery_payload(
        foreign.projection,
        foreign_worker,
        foreign_lease,
        verdict="pass",
        sequence=1,
        observed_graph_position=len(foreign.events) - 1,
    )
    foreign_callback["payload"]["output_records"][0]["record_id"] = "candidate-logical"
    assert not rejections(foreign.command("submit_callback", foreign_callback))
    for item in foreign.events:
        if not (
            (item.event_type == "node_created" and item.payload.get("node_id") == foreign_worker)
            or (
                item.event_type in {"file_state_accepted", "output_record_accepted"}
                and item.payload.get("producer_node_id") == foreign_worker
            )
        ):
            continue
        payload = deepcopy(item.payload)
        if item.event_type in {"file_state_accepted", "output_record_accepted"}:
            payload["graph_position"] = len(events) + 1
        events.append(
            item.model_copy(
                update={
                    "run_id": "decision-run",
                    "position": len(events) + 1,
                    "event_id": f"foreign-collision-{len(events) + 1}",
                    "payload": payload,
                }
            )
        )
    projection = build_projection(events)
    resolved = resolve_verification_decision_context(projection, "planner-plan")
    assert resolved.candidate_record_ids == ("candidate-core-record",)
    assert [item.record_id for item in resolved.mandatory_check_receipts] == ["check-final-record"]
    compiled = compile_verification_decision(
        projection,
        node_id="planner-plan",
        decision_request_id="audit-distinct-candidate-id",
        base_graph_position=len(events),
        answer=_all_a_answer(len(resolved.obligation_table)),
    )
    assert compiled.verification_record is not None
    assert compiled.verification_record.candidate_id == "candidate-core-record"
    assert compiled.verification_record.candidate_record_ids == ["candidate-core-record"]
    assert compiled.verification_record.file_state_record_ids == ["file-state-core-record"]
    assert compiled.verification_record.outcome == "passed"
    position = max(event.position for event in events)
    callback_events = [
        *events,
        graph_event("run_lifecycle_changed", {"to_state": "active"}, position=position + 1),
        graph_event(
            "node_state_changed",
            {"node_id": "planner-plan", "new_state": "running"},
            position=position + 2,
        ),
        graph_event(
            "lease_granted",
            {
                "node_id": "planner-plan",
                "lease_id": "verifier-lease",
                "generation": 1,
                "execution_id": "verifier-execution",
                "base_snapshot_id": "candidate-snapshot",
            },
            position=position + 3,
        ),
    ]
    report = compiled.verification_record.model_dump(mode="json")
    for field in (
        "candidate_record_id",
        "candidate_record_ids",
        "file_state_record_ids",
        "evaluated_record_ids",
        "provenance",
    ):
        report.pop(field, None)
    callback = apply_command(
        build_projection(callback_events),
        callback_events,
        "submit_callback",
        {
            "node_id": "planner-plan",
            "execution_id": "verifier-execution",
            "lease_id": "verifier-lease",
            "lease_generation": 1,
            "base_snapshot_id": "candidate-snapshot",
            "observed_graph_position": position + 3,
            "idempotency_key": "distinct-candidate-callback",
            "payload": {
                "output_records": [compiled.semantic_records[0].model_dump(mode="json"), report]
            },
            "is_mutating": True,
            "complete_node": False,
        },
        GraphCommandContext(run_id="decision-run", current_graph_position=position + 3),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert callback[0].event_type == "callback_accepted", callback
    accepted = next(
        event.payload
        for event in callback
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "verification_report"
    )
    assert accepted["candidate_record_ids"] == ["candidate-core-record"]
    assert accepted["file_state_record_ids"] == ["file-state-core-record"]


def test_final_audit_retains_transitive_requirement_authority_separately_from_proof_aliases() -> (
    None
):
    events = []
    for event in _audit_events():
        payload = deepcopy(event.payload)
        if payload.get("record_id") == "batch-report":
            payload["evaluated_record_ids"].append("requirement-core-record")
        events.append(event.model_copy(update={"payload": payload}))
    context = _verifier_context(events)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="audit-requirement-read-set",
        base_graph_position=context.graph_position,
        answer=_all_a_answer(len(resolved.obligation_table)),
    )
    assert compiled.verification_record is not None
    assert "requirement-core-record" in compiled.verification_record.evaluated_record_ids
    assert {"requirement-core-record", "REQ-CORE", "v1", "requirement-core"} <= set(
        compiled.read_set
    )
    assert "requirement-core-record" not in resolved.evidence_aliases.values()
    # Exercise the public callback command with the compiler's judgment
    # artifact. Omit the report citations so the callback must derive them
    # from the same authority that the typed decision compiler used.
    position = max(event.position for event in events)
    callback_events = [
        *events,
        graph_event("run_lifecycle_changed", {"to_state": "active"}, position=position + 1),
        graph_event(
            "node_state_changed",
            {
                "node_id": context.node_id,
                "new_state": "running",
                "trigger": "runtime_start_acknowledged",
            },
            position=position + 2,
        ),
        graph_event(
            "lease_granted",
            {
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "generation": context.lease_generation,
                "execution_id": context.execution_id,
                "base_snapshot_id": context.base_snapshot_id,
            },
            position=position + 3,
        ),
    ]
    report = compiled.verification_record.model_dump(mode="json")
    for field in (
        "candidate_record_id",
        "candidate_record_ids",
        "file_state_record_ids",
        "evaluated_record_ids",
        "provenance",
    ):
        report.pop(field, None)
    assert compiled.semantic_records
    callback = apply_command(
        build_projection(callback_events),
        callback_events,
        "submit_callback",
        {
            "node_id": context.node_id,
            "execution_id": context.execution_id,
            "lease_id": context.lease_id,
            "lease_generation": context.lease_generation,
            "base_snapshot_id": context.base_snapshot_id,
            "observed_graph_position": position + 3,
            "idempotency_key": "audit-callback-key",
            "payload": {
                "output_records": [
                    compiled.semantic_records[0].model_dump(mode="json"),
                    report,
                ]
            },
            "is_mutating": True,
            "complete_node": False,
        },
        GraphCommandContext(run_id=context.run_id, current_graph_position=position + 3),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert callback[0].event_type == "callback_accepted", callback
    reports = [
        event.payload
        for event in callback
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "verification_report"
    ]
    assert len(reports) == 1
    assert compiled.verification_record.evaluated_record_ids == reports[0]["evaluated_record_ids"]


def test_verification_packet_marks_missing_baseline_and_limits_receipt_claims() -> None:
    packet = _decision_packet(_verifier_context(_verification_events()))
    evidence = packet["bound_evidence"]
    assert evidence["execution_boundaries"][0]["availability"] == "unavailable"
    policy = evidence["judgment_policy"]
    assert "exact" in policy["receipt_scope_rule"]
    assert "prose" in policy["executable_check_rule"]
    assert "unavailable" in policy["missing_evidence_rule"]


def _governed_discovery_context() -> GraphDispatchContext:
    context = _discovery_context()
    events = []
    for event in context.graph_events:
        payload = deepcopy(event.payload)
        if payload.get("record_type") == "routine_snapshot":
            payload["value"]["dynamic_feature"]["hidden_oracle_command"] = "checker --case widget"
            payload["value"]["dynamic_feature"]["required_batch_commands"] = {
                "core": "checker --case widget --batch core"
            }
        events.append(event.model_copy(update={"payload": payload}))
    return replace(context, graph_events=events, graph_projection=build_projection(events))


def test_plan_packet_exposes_resolved_binding_and_executable_declaration_duty() -> None:
    packet = _decision_packet(_governed_discovery_context())
    policy = packet["bound_evidence"]["check_policy"]
    assert (
        policy["binding_invocations"]["dynamic_feature_hidden_oracle"]["command_text"]
        == "checker --case widget"
    )
    assert "checks" in policy["execution_declaration_rule"]
    assert "prose" in policy["execution_declaration_rule"]
    assert (
        policy["binding_invocations"]["dynamic_feature_hidden_oracle"]["execution_evidence"]
        is False
    )


def test_initial_plan_cannot_replace_frozen_exact_check_with_prose_and_broad_binding() -> None:
    context = _governed_discovery_context()
    answer = {
        "summary": "Implement the bounded task and execute its exact assigned command.",
        "batches": [
            {
                "key": "core",
                "objective": "Produce the required output.",
                "scope": ["output.txt"],
                "requirements": ["r1"],
                "acceptance": ["Run checker --case widget --batch core exactly."],
                "checks": [
                    {"name": "broader oracle", "command_binding": "dynamic_feature_hidden_oracle"}
                ],
            }
        ],
    }
    with pytest.raises(ValueError, match="required"):
        compile_implementation_plan(
            context.graph_projection,
            node_id=context.node_id,
            execution_id=context.execution_id,
            answer=answer,
        )
    answer["batches"][0]["checks"].append(
        {
            "name": "exact required batch invocation",
            "command_definition": {"cmd": "checker --case widget --batch core"},
        }
    )
    compiled = compile_implementation_plan(
        context.graph_projection,
        node_id=context.node_id,
        execution_id=context.execution_id,
        answer=answer,
    )
    assert compiled.semantic_record.value.content["batches"][0]["checks"][1][
        "command_definition"
    ] == {"cmd": "checker --case widget --batch core"}


def test_bounded_audit_packet_keeps_canonical_evidence_required() -> None:
    packet = _decision_packet(_verifier_context(_audit_events()))
    packet["bound_evidence"]["bound_records"]["irrelevant"] = [{"noise": "x" * 60_000}]
    rendered = _bounded_decision_json(packet, max_chars=30_000, family="verification_decision")
    assert '"canonical_evidence"' in rendered
    assert '"execution_boundaries"' in rendered
    assert len(rendered) <= 30_000


@pytest.mark.parametrize("mutation", ["foreign-candidate", "foreign-snapshot", "stale", "future"])
def test_audit_does_not_offer_foreign_stale_or_future_check_as_current_evidence(
    mutation: str,
) -> None:
    events = _audit_events()
    receipt_event = next(
        event for event in events if event.payload.get("record_id") == "check-core-record-1"
    )
    changed = deepcopy(receipt_event.payload)
    if mutation == "foreign-candidate":
        changed["candidate_id"] = changed["candidate_record_id"] = "foreign-candidate"
        changed["candidate_record_ids"] = ["foreign-candidate"]
        changed["value"]["candidate_record_ids"] = ["foreign-candidate"]
    elif mutation == "foreign-snapshot":
        changed["value"]["execution_snapshot_id"] = "foreign-snapshot"
    elif mutation in {"stale", "future"}:
        changed["record_id"] = "newer-check-record"
        changed["graph_position"] = len(events) + 1
        events.append(graph_event("output_record_accepted", changed, position=len(events) + 1))
        if mutation == "future":
            rewritten = []
            for event in events:
                payload = deepcopy(event.payload)
                if payload.get("record_id") == "batch-report":
                    payload["evaluated_record_ids"][0] = "newer-check-record"
                rewritten.append(event.model_copy(update={"payload": payload}))
            events = rewritten
    if mutation in {"foreign-candidate", "foreign-snapshot"}:
        events = [
            event.model_copy(update={"payload": changed}) if event is receipt_event else event
            for event in events
        ]
    context = _verifier_context(events)
    packet = _decision_packet(context)
    offered = set(packet["bound_evidence"]["evidence_aliases"].values())
    assert "check-core-record-1" not in offered
    assert "newer-check-record" not in offered
    assert packet["bound_evidence"]["unavailable_evidence"]
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    answer = _all_a_answer(len(resolved.obligation_table))
    answer["findings"][0]["grade"] = "F"
    answer["findings"][0]["reason"] = (
        "The exact required check is not established by current candidate evidence."
    )
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="unproven-check",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert (
        compiled.verification_record is not None
        and compiled.verification_record.outcome == "failed"
    )
    assert "check-core-record-1" not in compiled.verification_record.evaluated_record_ids
    assert "newer-check-record" not in compiled.verification_record.evaluated_record_ids
