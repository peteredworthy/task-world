"""Semantic policy queries used by final-gate command evaluation."""

from __future__ import annotations

from typing import Any, cast

from pydantic import ValidationError

from orchestrator.graph.decision_support import DecisionContractResolutionError
from orchestrator.graph.models import (
    CandidateRecord,
    CheckResultRecord,
    FileStateRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import FinalInvariantBlocker
from orchestrator.graph.projection_queries import (
    EvidenceClosureError,
    edges_view,
    effective_active_node_ids_view,
    file_state_records_view,
    input_bindings_view,
    input_bindings_for_node_view,
    node_payload_view,
    output_record_payloads_view,
)
from orchestrator.graph.semantic_applicability import (
    accepted_declared_batch_ids,
    effective_implementation_plan_records,
    implementation_plan_authority_errors,
    correction_superseded_task_region_id,
)
from orchestrator.graph.semantic_artifacts import declared_plan_batch_ids
from orchestrator.graph.verification_decision import resolve_verification_decision_context


def _current_final_acceptance_plan_order(
    projection: GraphProjection, declared_batch_ids: Any
) -> tuple[str, ...] | None:
    """Resolve the current accepted batch order without trusting an old node."""
    if implementation_plan_authority_errors(projection):
        raise ValueError("final acceptance has invalid selected implementation plan authority")
    orders: set[tuple[str, ...]] = set()
    for plan in effective_implementation_plan_records(projection).values():
        try:
            order = tuple(declared_plan_batch_ids(plan))
        except ValueError:
            # Valid semantic plans can intentionally declare no batch contract.
            continue
        if order:
            orders.add(order)
    if not orders:
        return None
    if declared_batch_ids is None:
        if len(orders) != 1:
            raise ValueError("final acceptance has ambiguous current plan batch order")
        return next(iter(orders))
    if not isinstance(declared_batch_ids, list) or not all(
        isinstance(item, str) and item for item in cast(list[Any], declared_batch_ids)
    ):
        raise ValueError("final acceptance has invalid declared batch order")
    declared = tuple(cast(list[str], declared_batch_ids))
    matching = {order for order in orders if set(order) == set(declared)}
    if matching != {declared}:
        raise ValueError("final acceptance batch order conflicts with current plan authority")
    return declared


def authoritative_final_acceptance_snapshot(
    projection: GraphProjection,
    node_id: str,
) -> tuple[FileStateRecord, VerificationReportRecord]:
    """Resolve the sole current final-batch snapshot or fail closed."""
    bindings = input_bindings_view(projection).get(node_id, {})
    bound_reports_by_port: list[tuple[str, str]] = []
    for port, binding in bindings.items():
        if not port.startswith("verification_report_") and port != "verification_evidence":
            continue
        if len(binding.record_ids) != 1:
            raise ValueError(f"final acceptance requires exactly one verification report at {port}")
        bound_reports_by_port.append((port, binding.record_ids[0]))
    bound_reports_by_port.sort(key=lambda item: _final_acceptance_port_order(item[0]))
    bound_report_ids = list(dict.fromkeys(record_id for _port, record_id in bound_reports_by_port))
    if not bound_report_ids:
        raise ValueError("final acceptance requires bound batch verification reports")

    records = output_record_payloads_view(projection)
    for record_id in bound_report_ids:
        report = records.get(record_id)
        if not isinstance(report, VerificationReportRecord) or report.outcome != "passed":
            raise ValueError("final acceptance requires exact passing batch verification reports")

    declared_batch_ids = (node_payload_view(projection, node_id) or {}).get("declared_batch_ids")
    plan_order = _current_final_acceptance_plan_order(projection, declared_batch_ids)
    final_batch_id: Any = None
    if plan_order is not None:
        final_batch_id = plan_order[-1]
    elif (
        isinstance(declared_batch_ids, list)
        and declared_batch_ids
        and isinstance(declared_batch_ids[-1], str)
    ):
        final_batch_id = declared_batch_ids[-1]
    elif bound_reports_by_port:
        final_bound_report = records.get(bound_reports_by_port[-1][1])
        if isinstance(final_bound_report, VerificationReportRecord):
            final_producer = (
                node_payload_view(
                    projection,
                    final_bound_report.producer_node_id,
                )
                or {}
            )
            final_batch_id = final_producer.get("declared_batch_id")
    if not isinstance(final_batch_id, str):
        raise ValueError("final acceptance cannot identify the final declared batch")

    if plan_order is not None:
        configured_batch_ids = set(plan_order)
    elif isinstance(declared_batch_ids, list):
        configured_batch_ids = {
            item for item in cast(list[Any], declared_batch_ids) if isinstance(item, str)
        }
    else:
        configured_batch_ids = {
            batch_id
            for record_id in bound_report_ids
            if isinstance(record := records.get(record_id), VerificationReportRecord)
            and isinstance(
                batch_id := (node_payload_view(projection, record.producer_node_id) or {}).get(
                    "declared_batch_id"
                ),
                str,
            )
        }
    current_reports, ambiguous_batches = authoritative_batch_verification_report_ids(
        projection, configured_batch_ids
    )
    if (
        final_batch_id not in configured_batch_ids
        or ambiguous_batches
        or set(current_reports) != configured_batch_ids
    ):
        raise ValueError(
            "final acceptance requires exactly one authoritative report for every declared batch"
        )
    if set(current_reports.values()) != set(bound_report_ids):
        raise ValueError("final acceptance is bound to stale batch verification evidence")
    report = records[current_reports[final_batch_id]]
    if not isinstance(report, VerificationReportRecord):
        raise ValueError("final acceptance authority resolved to a non-verification record")

    candidate_ids = list(dict.fromkeys(report.candidate_record_ids))
    singular_candidate_id = report.candidate_record_id
    if singular_candidate_id is not None and singular_candidate_id not in candidate_ids:
        candidate_ids.append(singular_candidate_id)
    if len(candidate_ids) != 1:
        raise ValueError(
            "final acceptance requires exactly one final candidate record in its verification report"
        )
    candidate = records.get(candidate_ids[0])
    if not isinstance(candidate, CandidateRecord):
        raise ValueError("final acceptance verification cites a missing final candidate record")

    file_state_ids = list(dict.fromkeys(report.file_state_record_ids))
    if len(file_state_ids) != 1:
        raise ValueError(
            "final acceptance requires exactly one final file-state record in its verification report"
        )
    candidate_file_state_ids = list(
        dict.fromkeys(
            [
                *candidate.file_state_record_ids,
                *candidate.value.file_state_record_ids,
                *(
                    [candidate.file_state_record_id]
                    if candidate.file_state_record_id is not None
                    else []
                ),
                *(
                    [candidate.value.file_state_record_id]
                    if candidate.value.file_state_record_id is not None
                    else []
                ),
            ]
        )
    )
    if candidate_file_state_ids != file_state_ids:
        raise ValueError(
            "final acceptance verification does not cite the final candidate's exact file state"
        )
    file_state = file_state_records_view(projection).get(file_state_ids[0])
    if file_state is None or file_state.compromised is True or file_state.verdict != "captured":
        raise ValueError("final acceptance final file-state record is unavailable or ineligible")
    if file_state.candidate_id not in {None, report.candidate_id, candidate.candidate_id}:
        raise ValueError("final acceptance final file state has mismatched candidate provenance")
    return file_state, report


def _final_acceptance_port_order(port: str) -> tuple[int, int | str]:
    prefix = "verification_report_batch_"
    if port.startswith(prefix):
        suffix = port[len(prefix) :]
        if suffix.isdigit():
            return (0, int(suffix))
    return (1, port)


def semantic_final_gate_blockers(
    projection: GraphProjection, final_gate_node_id: str
) -> list[FinalInvariantBlocker]:
    """Return semantic blockers for the current final-gate evidence set."""

    authority_errors = implementation_plan_authority_errors(projection)
    if authority_errors:
        return [
            {
                "kind": "invalid_declared_plan_authority",
                "support_ids": [record_id],
                "reason": reason,
            }
            for record_id, reason in sorted(authority_errors.items())
        ]
    declared_batches = accepted_declared_batch_ids(projection)
    if not declared_batches:
        return []
    gate_payload = node_payload_view(projection, final_gate_node_id) or {}
    configured = gate_payload.get("declared_batch_ids")
    configured_batches: set[str] = (
        {item for item in cast(list[Any], configured) if isinstance(item, str)}
        if isinstance(configured, list)
        else set()
    )
    if configured_batches != declared_batches:
        return [{"kind": "final_gate_batch_contract_mismatch", "node_id": final_gate_node_id}]

    records = output_record_payloads_view(projection)
    bindings = input_bindings_view(projection)
    gate_record_ids = {
        record_id
        for binding in bindings.get(final_gate_node_id, {}).values()
        for record_id in binding.record_ids
    }
    current_report_by_batch, ambiguous_batches = authoritative_batch_verification_report_ids(
        projection, declared_batches
    )
    active_node_ids = set(effective_active_node_ids_view(projection))
    payloads = {
        node_id: payload
        for node_id in active_node_ids
        if (payload := node_payload_view(projection, node_id)) is not None
    }
    edges = [
        edge.model_dump(mode="json")
        for edge in edges_view(projection).values()
        if edge.from_node_id in active_node_ids and edge.to_node_id in active_node_ids
    ]

    passed_batches = {
        batch_id
        for batch_id, record_id in current_report_by_batch.items()
        if record_id in gate_record_ids
    }
    batch_report_ids = {current_report_by_batch[batch_id] for batch_id in passed_batches}
    configured_batch_order = (
        [item for item in cast(list[Any], configured) if isinstance(item, str)]
        if isinstance(configured, list)
        else []
    )
    ordered_batch_report_ids = [
        current_report_by_batch[batch_id]
        for batch_id in configured_batch_order
        if batch_id in passed_batches
    ]
    expected_candidate_ids: list[str] = []
    expected_file_state_ids: list[str] = []
    for record_id in ordered_batch_report_ids:
        report = cast(VerificationReportRecord, records[record_id])
        for candidate_id in [
            *report.candidate_record_ids,
            *([report.candidate_record_id] if report.candidate_record_id is not None else []),
        ]:
            if candidate_id not in expected_candidate_ids:
                expected_candidate_ids.append(candidate_id)
        for file_state_id in report.file_state_record_ids:
            if file_state_id not in expected_file_state_ids:
                expected_file_state_ids.append(file_state_id)

    final_snapshot_id: str | None = None
    final_candidate_id: str | None = None
    if configured_batch_order and configured_batch_order[-1] in current_report_by_batch:
        final_report = cast(
            VerificationReportRecord,
            records[current_report_by_batch[configured_batch_order[-1]]],
        )
        final_candidate_id = final_report.candidate_id
        if len(final_report.file_state_record_ids) == 1:
            final_file_state = file_state_records_view(projection).get(
                final_report.file_state_record_ids[0]
            )
            if final_file_state is not None:
                final_snapshot_id = final_file_state.snapshot_id

    final_acceptance_record_ids = {
        record_id
        for record_id in gate_record_ids
        if isinstance(record := records.get(record_id), CheckResultRecord)
        and record.value.status == "passed"
        and record.value.classification == "passed"
        and payloads.get(record.producer_node_id, {}).get("semantic_stage") == "final_acceptance"
        and payloads.get(record.producer_node_id, {}).get("command_binding")
        == "dynamic_feature_acceptance"
        and (record.verification_report_record_ids or record.value.verification_report_record_ids)
        == ordered_batch_report_ids
        and (record.candidate_record_ids or record.value.candidate_record_ids)
        == expected_candidate_ids
        and (record.file_state_record_ids or record.value.file_state_record_ids)
        == expected_file_state_ids
        and record.candidate_id == final_candidate_id
        and final_snapshot_id is not None
        and record.value.execution_snapshot_id == final_snapshot_id
    }
    all_batch_report_ids = {
        record_id
        for record_id, record in records.items()
        if isinstance(record, VerificationReportRecord)
        and isinstance(
            (node := payloads.get(record.producer_node_id, {})).get("declared_batch_id"), str
        )
        and node.get("semantic_stage") in {"effectful_batch", "corrective_work"}
    }
    all_final_acceptance_record_ids = {
        record_id
        for record_id, record in records.items()
        if isinstance(record, CheckResultRecord)
        and payloads.get(record.producer_node_id, {}).get("semantic_stage") == "final_acceptance"
        and payloads.get(record.producer_node_id, {}).get("command_binding")
        == "dynamic_feature_acceptance"
    }
    final_audits = [
        record
        for record_id in sorted(gate_record_ids)
        if isinstance(record := records.get(record_id), VerificationReportRecord)
        and record.outcome == "passed"
        and payloads.get(record.producer_node_id, {}).get("semantic_stage") == "final_audit"
        and set(record.evaluated_record_ids) & all_batch_report_ids == batch_report_ids
        and len(final_acceptance_record_ids) == 1
        and set(record.evaluated_record_ids) & all_final_acceptance_record_ids
        == final_acceptance_record_ids
        and _runtime_audit_topology_valid(
            projection, record.producer_node_id, batch_report_ids, records, edges
        )
    ]
    final_acceptance_passed = bool(final_acceptance_record_ids)
    blockers: list[FinalInvariantBlocker] = [
        {
            "kind": "missing_declared_batch_verification",
            "batch_id": batch_id,
        }
        for batch_id in sorted(declared_batches - passed_batches)
    ]
    blockers.extend(
        {
            "kind": "ambiguous_declared_batch_verification",
            "batch_id": batch_id,
        }
        for batch_id in sorted(ambiguous_batches)
    )
    if not final_audits:
        blockers.append({"kind": "missing_final_independent_audit"})
    for audit in final_audits:
        if audit.value.judgment_artifact_record_id is None:
            continue
        # Re-resolve the accepted question at gate time. A passing report
        # alone cannot authorize a candidate after a broken causal handoff.
        try:
            context = resolve_verification_decision_context(projection, audit.producer_node_id)
            if context.candidate_record_ids != (audit.candidate_id,):
                raise DecisionContractResolutionError(
                    "audit subject differs from current authority"
                )
        except (DecisionContractResolutionError, EvidenceClosureError, ValidationError) as error:
            blockers.append(
                {
                    "kind": "invalid_final_audit_decision_evidence",
                    "node_id": audit.producer_node_id,
                    "reason": str(error)[:500],
                    "support_ids": [audit.record_id],
                }
            )
    if not final_acceptance_passed:
        blockers.append({"kind": "missing_dynamic_feature_acceptance"})
    return blockers


def authoritative_batch_verification_report_ids(
    projection: GraphProjection,
    declared_batches: set[str],
) -> tuple[dict[str, str], set[str]]:
    """Return the sole active, topology-valid report for each declared batch.

    Corrective reports supersede originals only when their exact failed-evidence
    lineage is valid. Acceptance execution and final completion share this query.
    """

    records = output_record_payloads_view(projection)
    active_node_ids = set(effective_active_node_ids_view(projection))
    payloads = {
        node_id: payload
        for node_id in active_node_ids
        if (payload := node_payload_view(projection, node_id)) is not None
    }
    edges = [
        edge.model_dump(mode="json")
        for edge in edges_view(projection).values()
        if edge.from_node_id in active_node_ids and edge.to_node_id in active_node_ids
    ]
    originals: dict[str, list[str]] = {batch_id: [] for batch_id in declared_batches}
    corrections: dict[str, list[str]] = {batch_id: [] for batch_id in declared_batches}
    for record_id, record in records.items():
        if not isinstance(record, VerificationReportRecord) or record.outcome != "passed":
            continue
        producer = payloads.get(record.producer_node_id, {})
        batch_id = producer.get("declared_batch_id")
        valid_batch_stage = producer.get("semantic_stage") == "effectful_batch" or (
            isinstance(batch_id, str)
            and _corrective_batch_report_supersedes_region(
                projection, record, batch_id, records, payloads
            )
        )
        if (
            valid_batch_stage
            and isinstance(batch_id, str)
            and batch_id in declared_batches
            and _runtime_batch_report_topology_valid(
                projection, record, batch_id, payloads, edges, records
            )
        ):
            target = (
                corrections if producer.get("semantic_stage") == "corrective_work" else originals
            )
            target[batch_id].append(record_id)
    current: dict[str, str] = {}
    ambiguous: set[str] = set()
    for batch_id in declared_batches:
        candidates = corrections[batch_id] or originals[batch_id]
        if len(candidates) == 1:
            current[batch_id] = candidates[0]
        elif len(candidates) > 1:
            ambiguous.add(batch_id)
    return current, ambiguous


def _corrective_batch_report_supersedes_region(
    projection: GraphProjection,
    report: VerificationReportRecord,
    batch_id: str,
    records: dict[str, Any],
    payloads: dict[str, dict[str, Any]],
) -> bool:
    verifier = payloads.get(report.producer_node_id, {})
    if (
        verifier.get("semantic_stage") != "corrective_work"
        or verifier.get("declared_batch_id") != batch_id
        or verifier.get("recovery_reason") != "failed_verification"
    ):
        return False
    candidate_ids = set(report.candidate_record_ids)
    if report.candidate_record_id is not None:
        candidate_ids.add(report.candidate_record_id)
    for candidate_id in candidate_ids:
        candidate = records.get(candidate_id)
        if not isinstance(candidate, CandidateRecord):
            continue
        worker = payloads.get(candidate.producer_node_id, {})
        superseded_region_id = correction_superseded_task_region_id(projection, worker)
        if (
            superseded_region_id is not None
            and candidate.supersedes_task_region_id == superseded_region_id
            and worker.get("declared_batch_id") == batch_id
            and verifier.get("recovery_of_node_id") == worker.get("recovery_of_node_id")
            and verifier.get("recovery_of_record_id") == worker.get("recovery_of_record_id")
            and verifier.get("failed_candidate_id") == worker.get("failed_candidate_id")
        ):
            return True
    return False


def _runtime_batch_report_topology_valid(
    projection: GraphProjection,
    report: VerificationReportRecord,
    batch_id: str,
    payloads: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    records: dict[str, Any],
) -> bool:
    verifier_id = report.producer_node_id
    verifier = payloads.get(verifier_id, {})
    region_id = verifier.get("task_region_id")
    incoming = [edge for edge in edges if edge.get("to_node_id") == verifier_id]
    worker_ids = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if edge.get("to_port") == "candidate_under_test"
        and isinstance(edge.get("from_node_id"), str)
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("kind") == "worker"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("declared_batch_id")
        == batch_id
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("task_region_id") == region_id
    }
    if not worker_ids:
        return False
    candidate_ids = set(report.candidate_record_ids)
    if report.candidate_record_id is not None:
        candidate_ids.add(report.candidate_record_id)
    if not any(
        (candidate := records.get(record_id)) is not None
        and candidate.producer_node_id in worker_ids
        for record_id in candidate_ids
    ):
        return False
    check_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if str(edge.get("to_port", "")).startswith("check_result")
        and isinstance(edge.get("from_node_id"), str)
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("kind") == "check"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("declared_batch_id")
        == batch_id
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("task_region_id") == region_id
    }
    if not check_sources:
        return False
    verifier_bindings = input_bindings_for_node_view(projection, verifier_id)
    bound_check_ids = {
        record_id
        for port, binding in verifier_bindings.items()
        if port.startswith("check_result")
        for record_id in binding.record_ids
    }
    return all(
        any(
            (check := records.get(record_id)) is not None
            and check.producer_node_id == check_source
            and _record_terminal_value(check.model_dump(mode="json"), "status") == "passed"
            and _record_terminal_value(check.model_dump(mode="json"), "classification") == "passed"
            and record_id in report.evaluated_record_ids
            for record_id in bound_check_ids
        )
        for check_source in check_sources
    )


def _runtime_audit_topology_valid(
    projection: GraphProjection,
    audit_node_id: str,
    batch_report_ids: set[str],
    records: dict[str, Any],
    edges: list[dict[str, Any]],
) -> bool:
    audit_bindings = input_bindings_for_node_view(projection, audit_node_id)
    bound_ids = {
        record_id for binding in audit_bindings.values() for record_id in binding.record_ids
    }
    if not batch_report_ids.issubset(bound_ids):
        return False
    incoming_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in edges
        if edge.get("to_node_id") == audit_node_id and isinstance(edge.get("from_node_id"), str)
    }
    return all(
        isinstance(report := records.get(record_id), VerificationReportRecord)
        and report.producer_node_id in incoming_sources
        for record_id in batch_report_ids
    )


def _record_terminal_value(payload: dict[str, Any], field: str) -> Any:
    direct = payload.get(field)
    if direct is not None:
        return direct
    value = payload.get("value")
    return cast(dict[str, Any], value).get(field) if isinstance(value, dict) else None


__all__ = [
    "authoritative_batch_verification_report_ids",
    "authoritative_final_acceptance_snapshot",
    "semantic_final_gate_blockers",
]
