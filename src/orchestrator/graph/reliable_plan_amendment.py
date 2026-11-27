"""Controller-owned reliable-plan amendment and correction construction.

The planner-facing macro module supplies the public argument and catalog
boundary.  This module owns the independently testable construction of
replacement-plan handoffs and evidence-bound corrective regions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, cast

from orchestrator.graph.decision_contracts import (
    DECISION_PLAN_SCHEMA_ID,
    DECISION_PLAN_SCHEMA_VERSION,
)
from orchestrator.graph.reliable_plan_successor import create_decision_successor_ops
from orchestrator.graph.decisions import resolve_decision_applicability
from orchestrator.graph.models import (
    CheckResultRecord,
    GapClassificationRecord,
    SemanticArtifactRecord,
    VerificationReportRecord,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    effective_active_node_ids_view,
    input_bindings_for_node_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    output_record_payload_view,
    output_record_payloads_view,
)


@dataclass(frozen=True)
class ReliablePlanAmendmentPrimitives:
    """Canonical low-level operation builders used by this constructor family."""

    operation_token: Callable[[str, str, str, str], str]
    resolve_requirement_bindings: Callable[..., list[tuple[str, str]]]
    create_work_region: Callable[..., list[dict[str, Any]]]
    create_plan_verification: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_successor_planner: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_gap_planner: Callable[[dict[str, Any]], list[dict[str, Any]]]
    requirement_input_ports: Callable[[dict[str, Any]], list[dict[str, Any]]]
    requirement_edges: Callable[[dict[str, Any], str], list[dict[str, Any]]]
    accepted_plan_and_verifier: Callable[..., tuple[SemanticArtifactRecord, str]]
    declared_batch_ids_from_plan: Callable[[SemanticArtifactRecord], list[str]]
    batch_verifier_ids: Callable[[GraphProjection], dict[str, str]]
    finalization_ops: Callable[..., list[dict[str, Any]]]
    stamp_semantic_decisions: Callable[..., None]
    bind_exact_requirements: Callable[..., None]
    bind_decision_successors: Callable[..., list[dict[str, Any]]]


def compile_reliable_plan_correction_ops(
    *,
    projection: GraphProjection,
    proposed_by_node_id: str,
    patch_id: str,
    operation_key: str,
    scope: str,
    objective: str,
    acceptance: list[str],
    checks: list[dict[str, Any]],
    rubric: list[str],
    requirement_ids: list[str],
    requirement_sources: list[str],
    requirement_bindings: tuple[tuple[str, str], ...],
    classification_record_id: str,
    primitives: ReliablePlanAmendmentPrimitives,
) -> list[dict[str, Any]]:
    """Materialize the controller-owned bounded correction topology."""
    parent = node_payload_view(projection, proposed_by_node_id) or {}
    skeleton_id = parent.get("reliable_plan_skeleton_id")
    if not isinstance(skeleton_id, str):
        raise ValueError("correction requires frozen reliable-plan authority")
    token = primitives.operation_token(skeleton_id, proposed_by_node_id, operation_key, patch_id)
    args = {
        "operation_key": operation_key,
        "dependencies": [],
        "checks": checks,
        "classified_gap_record_id": classification_record_id,
    }
    ops = construct_reliable_plan_batch_correction(
        args,
        projection=projection,
        proposed_by_node_id=proposed_by_node_id,
        token=token,
        scope=scope,
        objective=objective,
        acceptance=acceptance,
        rubric=rubric,
        checks=checks,
        requirement_ids=requirement_ids,
        requirement_sources=requirement_sources,
        requirement_bindings=list(requirement_bindings),
        classification_record_id=classification_record_id,
        primitives=primitives,
    )
    return primitives.bind_decision_successors(
        ops, projection=projection, proposed_by_node_id=proposed_by_node_id
    )


def compile_reliable_plan_amendment_ops(
    *,
    projection: GraphProjection,
    proposed_by_node_id: str,
    patch_id: str,
    operation_key: str,
    amendment_record_id: str,
    prospective_plan: dict[str, Any],
    reason: str,
    planning_horizon: int,
    remaining_horizons: int,
    requirement_ids: list[str],
    trusted_requirement_record_ids: tuple[str, ...],
    successor_requirement_ids: list[str],
    trusted_successor_requirement_record_ids: tuple[str, ...],
    horizon_verification_source_node_id: str,
    primitives: ReliablePlanAmendmentPrimitives,
    preserves_verified_plan: bool = True,
    initial_discovery_acceptance: list[str] | None = None,
    initial_discovery_rubric: list[str] | None = None,
    failed_batch_verification_record_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build only the independently verified replacement-plan handoff."""
    parent = node_payload_view(projection, proposed_by_node_id) or {}
    if parent.get("semantic_stage") not in {"successor_planning", "gap_planning"}:
        raise ValueError("plan amendment requires an authorized decision planner")
    batches = cast(list[dict[str, Any]] | None, prospective_plan.get("batches"))
    if not isinstance(batches, list) or planning_horizon < 1 or planning_horizon > len(batches):
        raise ValueError("plan amendment has no selected replacement horizon")
    selected = batches[planning_horizon - 1]
    if not isinstance(selected.get("key"), str):
        raise ValueError("plan amendment selected batch is malformed")
    requirement_bindings = primitives.resolve_requirement_bindings(
        projection, requirement_ids, trusted_record_ids=trusted_requirement_record_ids
    )
    requirement_sources = [producer for _record_id, producer in requirement_bindings]
    successor_requirement_bindings = primitives.resolve_requirement_bindings(
        projection,
        successor_requirement_ids,
        trusted_record_ids=trusted_successor_requirement_record_ids,
    )
    successor_requirement_sources = [
        producer for _record_id, producer in successor_requirement_bindings
    ]
    token = primitives.operation_token(
        cast(str, parent["reliable_plan_skeleton_id"]),
        proposed_by_node_id,
        operation_key,
        patch_id,
    )
    verifier_id = f"verifier-plan-amendment-{token}"
    successor_id = f"planner-successor-amendment-{token}"
    acceptance = (
        [
            "The superseding plan preserves every accepted batch and all existing requirements.",
            "Refinements are addition-only, within frozen scope, and dependency ordered.",
            f"The amendment addresses the bounded reason: {reason}",
        ]
        if preserves_verified_plan
        else [
            *(initial_discovery_acceptance or []),
            "The full corrected initial plan covers every frozen requirement and resolves "
            "the failed independent plan-verification findings.",
            "The proposed work and substantive validation are feasible, safe, and correctly "
            "ordered before implementation; no completed implementation evidence is required.",
            f"The replacement addresses the bounded reason: {reason}",
        ]
    )
    ops = [
        *primitives.create_plan_verification(
            {
                "region_id": f"plan-amendment-verification-{token}",
                "semantic_schema_id": DECISION_PLAN_SCHEMA_ID,
                "semantic_schema_version": DECISION_PLAN_SCHEMA_VERSION,
                "objective": "Independently verify the controller-built superseding plan.",
                "acceptance": acceptance,
                "requirement_source_node_ids": requirement_sources,
                "artifact_source_node_id": proposed_by_node_id,
                "verifier_id": verifier_id,
                "rubric": (
                    acceptance
                    if preserves_verified_plan
                    else list(dict.fromkeys([*(initial_discovery_rubric or []), *acceptance]))
                ),
            }
        ),
        *primitives.create_successor_planner(
            {
                "region_id": f"successor-amendment-{token}",
                "node_id": successor_id,
                "evidence_source_node_id": (
                    verifier_id if planning_horizon == 1 else horizon_verification_source_node_id
                ),
                "evidence_source_port": "verification_report",
                "planning_horizon": planning_horizon,
                "semantic_schema_id": DECISION_PLAN_SCHEMA_ID,
                "semantic_schema_version": DECISION_PLAN_SCHEMA_VERSION,
                "plan_source_node_id": proposed_by_node_id,
                "plan_verification_source_node_id": verifier_id,
                "requirement_source_node_ids": successor_requirement_sources,
            }
        ),
        *primitives.create_gap_planner(
            {
                "region_id": f"recovery-plan-amendment-{token}",
                "node_id": f"planner-gap-plan-amendment-{token}",
                "evidence_source_node_id": verifier_id,
                "evidence_source_port": "verification_report",
            }
        ),
    ]
    for operation in ops:
        raw_node = operation.get("node")
        if operation.get("op") != "create_node" or not isinstance(raw_node, dict):
            continue
        node = cast(dict[str, Any], raw_node)
        if node.get("node_id") in {verifier_id, successor_id}:
            node["accepted_plan_amendment_record_id"] = amendment_record_id
        if node.get("node_id") in {verifier_id, successor_id} or node.get("role") == "gap_planner":
            node["planning_horizon"] = planning_horizon
        if node.get("node_id") == successor_id:
            node["reliable_plan_remaining_horizons"] = remaining_horizons
            node["scope"] = selected["key"]
            if failed_batch_verification_record_id is not None:
                failure = output_record_payload_view(
                    projection, failed_batch_verification_record_id
                )
                if not isinstance(failure, VerificationReportRecord) or failure.outcome != "failed":
                    raise ValueError("amendment rework requires exact failed verification")
                node["recovery_of_record_id"] = failure.record_id
                node["recovery_of_node_id"] = failure.producer_node_id
                node["recovery_reason"] = "failed_verification"
                node["failed_candidate_id"] = failure.candidate_id
                node["inputs"].append(
                    {
                        "port": "verification_evidence",
                        "direction": "input",
                        "schema": "VerificationReport",
                        "required": True,
                    }
                )
                node.setdefault("outputs", []).append(
                    {
                        "port": "classified_gap",
                        "direction": "output",
                        "schema": "GapClassification",
                        "record_layers": ["graph_record"],
                        "required": False,
                    }
                )
                ops.append(
                    {
                        "op": "create_edge",
                        "edge_id": f"edge-{failure.producer_node_id}-failed-rework-to-{successor_id}",
                        "from_node_id": failure.producer_node_id,
                        "from_port": "verification_report",
                        "to_node_id": successor_id,
                        "to_port": "verification_evidence",
                        "required": True,
                        "dependency_type": "input_binding",
                        "accepted_record_selector": {
                            "record_id": failure.record_id,
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "failed",
                        },
                        "prompt_hydration_policy": "structured_json",
                    }
                )
    for operation in ops:
        if (
            operation.get("op") != "create_edge"
            or operation.get("from_node_id") != proposed_by_node_id
        ):
            continue
        if operation.get("from_port") != "semantic_artifact":
            continue
        selector = operation.get("accepted_record_selector")
        if isinstance(selector, dict):
            cast(dict[str, Any], selector)["record_id"] = amendment_record_id
    primitives.bind_exact_requirements(ops, requirement_bindings)
    primitives.bind_exact_requirements(
        ops, successor_requirement_bindings, target_node_ids={successor_id}
    )
    return primitives.bind_decision_successors(
        ops, projection=projection, proposed_by_node_id=proposed_by_node_id
    )


def construct_reliable_plan_batch_correction(
    args: dict[str, Any],
    *,
    projection: GraphProjection,
    proposed_by_node_id: str,
    token: str,
    scope: str,
    objective: str,
    acceptance: list[str],
    rubric: list[str],
    checks: list[dict[str, Any]],
    requirement_ids: list[str],
    requirement_sources: list[str],
    requirement_bindings: list[tuple[str, str]],
    classification_record_id: str | None = None,
    primitives: ReliablePlanAmendmentPrimitives,
) -> list[dict[str, Any]]:
    """Construct one exact failed-batch correction from durable evidence."""
    parent = node_payload_view(projection, proposed_by_node_id) or {}
    records = output_record_payloads_view(projection)
    classifications = [
        record
        for record in records.values()
        if isinstance(record, GapClassificationRecord)
        and record.producer_node_id == proposed_by_node_id
        and record.value.classification == "corrective_work_required"
    ]
    active_leases = [
        lease
        for lease in leases_view(projection).values()
        if lease.node_id == proposed_by_node_id and lease.state == "active"
    ]
    if classification_record_id is not None:
        if not classification_record_id:
            raise ValueError("reliable-plan correction classification identity is empty")
    elif len(classifications) == 1:
        classification_record_id = classifications[0].record_id
    elif not classifications and len(active_leases) == 1:
        classification_record_id = f"classified-gap-{active_leases[0].execution_id}"
    else:
        raise ValueError(
            "reliable-plan correction requires one accepted or execution-promised corrective "
            "gap classification from the proposing gap planner"
        )

    recovery_record_id = parent.get("recovery_of_record_id")
    bound_ids = (
        {recovery_record_id}
        if isinstance(recovery_record_id, str)
        else {
            record_id
            for binding in input_bindings_for_node_view(projection, proposed_by_node_id).values()
            for record_id in binding.record_ids
        }
    )
    for record_id in tuple(bound_ids):
        record = records.get(record_id)
        if isinstance(record, VerificationReportRecord):
            bound_ids.update(record.evaluated_record_ids)
        if isinstance(record, CheckResultRecord):
            bound_ids.update(record.evaluated_record_ids)
            bound_ids.update(record.verification_report_record_ids)
    bound_reports = [
        record
        for record in records.values()
        if isinstance(record, VerificationReportRecord) and record.record_id in bound_ids
    ]
    bound_checks = [
        record
        for record in records.values()
        if isinstance(record, CheckResultRecord) and record.record_id in bound_ids
    ]
    failed_reports = [record for record in bound_reports if record.outcome == "failed"]
    failed_acceptance = [record for record in bound_checks if record.value.status == "failed"]
    if len(failed_reports) == 1:
        failed_report = failed_reports[0]
        failed_stage = (node_payload_view(projection, failed_report.producer_node_id) or {}).get(
            "semantic_stage"
        )
        correction_trigger = (
            "failed_final_audit" if failed_stage == "final_audit" else "failed_batch"
        )
    elif len(failed_acceptance) == 1:
        failed_acceptance_record = failed_acceptance[0]
        acceptance_node = (
            node_payload_view(projection, failed_acceptance_record.producer_node_id) or {}
        )
        if acceptance_node.get("semantic_stage") != "final_acceptance":
            raise ValueError(
                "reliable-plan correction requires failed batch verification, final acceptance, "
                "or final audit evidence"
            )
        cited_reports = [
            record
            for record in records.values()
            if isinstance(record, VerificationReportRecord)
            and record.outcome == "passed"
            and record.record_id in failed_acceptance_record.evaluated_record_ids
            and record.candidate_id == failed_acceptance_record.candidate_id
            and (node_payload_view(projection, record.producer_node_id) or {}).get(
                "declared_batch_id"
            )
            == scope
        ]
        if len(cited_reports) != 1:
            raise ValueError(
                "failed final acceptance must cite one exact passing report for its final batch"
            )
        failed_report = cited_reports[0]
        correction_trigger = "failed_final_acceptance"
    else:
        raise ValueError(
            "reliable-plan correction requires one exact failed batch verification, final "
            "acceptance, or final audit result"
        )
    failed_verifier = node_payload_view(projection, failed_report.producer_node_id) or {}
    plan_record, plan_verifier_id = primitives.accepted_plan_and_verifier(
        projection, scope, bound_node_id=proposed_by_node_id
    )
    declared_batch_ids = primitives.declared_batch_ids_from_plan(plan_record)
    if correction_trigger == "failed_final_audit":
        batch_id = declared_batch_ids[-1]
        horizon = len(declared_batch_ids)
    else:
        batch_id = failed_verifier.get("declared_batch_id")
        horizon = failed_verifier.get("planning_horizon")
    if batch_id != scope:
        raise ValueError("correction scope must equal the failed declared batch identity")
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 1:
        raise ValueError("failed reliable-plan batch is missing its planning horizon")
    evaluated_ids = set(failed_report.evaluated_record_ids)
    if correction_trigger == "failed_final_acceptance":
        evaluated_ids.update(record.record_id for record in failed_acceptance)
    evidence_checks = [
        record
        for record_id, record in records.items()
        if record_id in evaluated_ids
        and isinstance(record, CheckResultRecord)
        and (
            (correction_trigger == "failed_final_audit" and record.value.status == "passed")
            or (correction_trigger != "failed_final_audit" and record.value.status == "failed")
        )
    ]
    if not evidence_checks and correction_trigger == "failed_batch":
        evidence_checks = [
            record
            for record_id, record in records.items()
            if record_id in evaluated_ids
            and isinstance(record, CheckResultRecord)
            and record.value.status == "passed"
            and record.candidate_id == failed_report.candidate_id
            and (node_payload_view(projection, record.producer_node_id) or {}).get(
                "declared_batch_id"
            )
            == scope
            and (node_payload_view(projection, record.producer_node_id) or {}).get("task_region_id")
            == failed_verifier.get("task_region_id")
        ]
        if evidence_checks:
            correction_trigger = "failed_semantic_verification"
    if not evidence_checks:
        raise ValueError(
            "reliable-plan correction requires exact acceptance/check evidence in its closure"
        )

    correction_worker_id = f"worker-corrective-{token}"
    correction_verifier_id = f"verifier-corrective-{token}"
    region_id = "corrective_work_region"
    ops = primitives.create_work_region(
        {
            "region_id": region_id,
            "candidate_id": f"candidate-corrective-{token}",
            "worker_id": correction_worker_id,
            "verifier_id": correction_verifier_id,
            "objective": objective,
            "access_mode": "write",
            "acceptance": acceptance,
            "checks": checks,
            "rubric": rubric,
            "classified_gap_source_node_id": proposed_by_node_id,
            "failed_verification_source_node_id": failed_report.producer_node_id,
            "evidence_check_source_node_ids": [
                record.producer_node_id for record in evidence_checks
            ],
            "evidence_check_record_ids": [record.record_id for record in evidence_checks],
            "failed_verification_record_id": failed_report.record_id,
            "failed_check_record_ids": [
                record.record_id for record in evidence_checks if record.value.status == "failed"
            ],
            "classified_gap_record_id": classification_record_id,
            "declared_batch_id": scope,
            "planning_horizon": horizon,
            "base_snapshot_selection": "rejected_candidate",
            "base_snapshot_candidate_id": failed_report.candidate_id,
            "requirement_source_node_ids": requirement_sources,
        },
        corrective=True,
        proposed_by_node_id=proposed_by_node_id,
    )
    correction_worker = next(
        cast(dict[str, Any], op["node"])
        for op in ops
        if op.get("op") == "create_node"
        and isinstance(op.get("node"), dict)
        and cast(dict[str, Any], op["node"]).get("node_id") == correction_worker_id
    )
    correction_worker["correction_trigger"] = correction_trigger
    correction_worker["inputs"] = [
        {
            "port": "classified_gap",
            "direction": "input",
            "schema": "GapClassification",
            "required": True,
        },
        {
            "port": "verification_report",
            "direction": "input",
            "schema": "VerificationReport",
            "required": True,
        },
        {"port": "check_result", "direction": "input", "schema": "CheckResult", "required": True},
        *primitives.requirement_input_ports({"requirement_source_node_ids": requirement_sources}),
    ]
    correction_verifier = next(
        cast(dict[str, Any], op["node"])
        for op in ops
        if op.get("op") == "create_node"
        and isinstance(op.get("node"), dict)
        and cast(dict[str, Any], op["node"]).get("node_id") == correction_verifier_id
    )
    correction_verifier["correction_trigger"] = correction_trigger
    correction_verifier["inputs"] = [
        {
            "port": "candidate_under_test",
            "direction": "input",
            "schema": "ImplementationCandidate",
            "required": True,
        },
        *[
            {
                "port": f"check_result_{index}",
                "direction": "input",
                "schema": "CheckResult",
                "required": True,
            }
            for index, _check in enumerate(checks, start=1)
        ],
        *primitives.requirement_input_ports({"requirement_source_node_ids": requirement_sources}),
    ]
    expected_check_status = (
        "passed"
        if correction_trigger in {"failed_final_audit", "failed_semantic_verification"}
        else "failed"
    )
    expected_report_outcome = (
        "passed" if correction_trigger == "failed_final_acceptance" else "failed"
    )
    for op in ops:
        if (
            op.get("op") == "create_edge"
            and op.get("to_node_id") == correction_worker_id
            and op.get("to_port") == "check_result"
            and isinstance(op.get("accepted_record_selector"), dict)
        ):
            cast(dict[str, Any], op["accepted_record_selector"])["status"] = expected_check_status
        if (
            op.get("op") == "create_edge"
            and op.get("to_node_id") == correction_worker_id
            and op.get("to_port") == "verification_report"
            and isinstance(op.get("accepted_record_selector"), dict)
        ):
            cast(dict[str, Any], op["accepted_record_selector"])["outcome"] = (
                expected_report_outcome
            )
    requirement_args = {"requirement_source_node_ids": requirement_sources}
    ops.extend(primitives.requirement_edges(requirement_args, correction_worker_id))
    ops.extend(primitives.requirement_edges(requirement_args, correction_verifier_id))
    for node_id in sorted(node_kinds_view(projection)):
        node = node_payload_view(projection, node_id) or {}
        stale_successor = (
            node.get("kind") == "planner"
            and node.get("role") == "planner"
            and node.get("semantic_stage") == "successor_planning"
            and node.get("planning_horizon") == horizon + 1
        )
        stale_finalization = (
            node.get("semantic_stage") in {"final_acceptance", "final_audit", "final_gate"}
            or node.get("kind") == "final_gate"
        )
        stale_final_recovery = (
            horizon >= len(declared_batch_ids)
            and node.get("kind") == "planner"
            and node.get("role") == "gap_planner"
        )
        if (
            node_id in effective_active_node_ids_view(projection)
            and node_id != proposed_by_node_id
            and (stale_successor or stale_finalization or stale_final_recovery)
        ):
            ops.append({"op": "retire_node", "node_id": node_id})
    successor_requirement_bindings: list[tuple[str, str]] = []
    if horizon < len(declared_batch_ids):
        successor_args = {
            "region_id": f"successor-corrective-{token}",
            "node_id": f"planner-successor-corrective-{token}",
            "evidence_source_node_id": correction_verifier_id,
            "planning_horizon": horizon + 1,
        }
        if resolve_decision_applicability(projection, proposed_by_node_id) is not None:
            successor_ops = create_decision_successor_ops(
                projection=projection,
                plan_record=plan_record,
                plan_verifier_node_id=plan_verifier_id,
                create_successor_planner=primitives.create_successor_planner,
                region_id=f"successor-corrective-{token}",
                node_id=f"planner-successor-corrective-{token}",
                evidence_source_node_id=correction_verifier_id,
                planning_horizon=horizon + 1,
            )
            successor_requirement_bindings = [
                (op["accepted_record_selector"]["record_id"], op["from_node_id"])
                for op in successor_ops
                if op.get("op") == "create_edge"
                and str(op.get("to_port", "")).startswith("requirement_")
            ]
            ops.extend(successor_ops)
        else:
            ops.extend(
                primitives.create_successor_planner(
                    {**successor_args, "evidence_source_port": "verification_report"}
                )
            )
        ops.extend(
            primitives.create_gap_planner(
                {
                    "region_id": f"recovery-corrective-{token}",
                    "node_id": f"planner-gap-corrective-{token}",
                    "evidence_source_node_id": correction_verifier_id,
                    "evidence_source_port": "verification_report",
                }
            )
        )
    else:
        batch_verifiers = {
            **primitives.batch_verifier_ids(projection),
            scope: correction_verifier_id,
        }
        missing_batches = sorted(set(declared_batch_ids) - set(batch_verifiers))
        if missing_batches:
            raise ValueError(
                "final reliable-plan correction is missing prior batch verifiers: "
                + ", ".join(missing_batches)
            )
        ops.extend(
            primitives.finalization_ops(
                token=f"corrective-{token}",
                region_id=region_id,
                declared_batch_ids=declared_batch_ids,
                batch_verifiers=batch_verifiers,
                rubric=rubric,
                acceptance=acceptance,
            )
        )
        for label, source_id, source_port in (
            ("batch", correction_verifier_id, "verification_report"),
            ("acceptance", f"check-final-acceptance-corrective-{token}", "check_result"),
            ("audit", f"verifier-final-audit-corrective-{token}", "verification_report"),
        ):
            ops.extend(
                primitives.create_gap_planner(
                    {
                        "region_id": f"recovery-corrective-{label}-{token}",
                        "node_id": f"planner-gap-corrective-{label}-{token}",
                        "evidence_source_node_id": source_id,
                        "evidence_source_port": source_port,
                    }
                )
            )
    for operation in ops:
        node = operation.get("node")
        if (
            operation.get("op") == "create_node"
            and isinstance(node, dict)
            and cast(dict[str, Any], node).get("role") == "gap_planner"
        ):
            cast(dict[str, Any], node)["planning_horizon"] = horizon
    primitives.stamp_semantic_decisions(
        ops,
        scope=scope,
        objective=objective,
        requirement_ids=requirement_ids,
        dependencies=list(cast(list[str], args.get("dependencies", []))),
        acceptance=acceptance,
        checks=cast(list[dict[str, Any]], args["checks"]),
        rubric=rubric,
        operation_key=str(args["operation_key"]),
    )
    primitives.bind_exact_requirements(ops, requirement_bindings)
    if successor_requirement_bindings:
        primitives.bind_exact_requirements(
            ops,
            successor_requirement_bindings,
            target_node_ids={f"planner-successor-corrective-{token}"},
        )
    return ops
