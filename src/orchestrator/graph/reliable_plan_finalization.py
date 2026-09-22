"""Controller-owned reliable-plan finalization construction.

The planner-facing macro module retains its typed tool boundary.  This module
owns the final acceptance, audit, and final-gate topology that is appended only
after the reliable-plan constructor has established exact batch verification
authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ReliablePlanFinalizationPrimitives:
    """Canonical low-level builders needed by finalization construction."""

    edge: Callable[..., dict[str, Any]]
    max_attempts: int


def compile_reliable_plan_finalization_ops(
    *,
    token: str,
    region_id: str,
    declared_batch_ids: list[str],
    batch_verifiers: dict[str, str],
    rubric: list[str],
    acceptance: list[str],
    primitives: ReliablePlanFinalizationPrimitives,
) -> list[dict[str, Any]]:
    """Build the ordered final acceptance, audit, and gate topology."""
    acceptance_id = f"check-final-acceptance-{token}"
    audit_id = f"verifier-final-audit-{token}"
    gate_id = f"final-gate-{token}"
    batch_inputs = [
        {
            "port": f"verification_report_batch_{index}",
            "direction": "input",
            "schema": "VerificationReport",
            "required": True,
        }
        for index, _batch_id in enumerate(declared_batch_ids, start=1)
    ]
    ops: list[dict[str, Any]] = [
        {
            "op": "create_node",
            "node": {
                "node_id": acceptance_id,
                "kind": "check",
                "role": "acceptance_gate",
                "state": "planned",
                "semantic_stage": "final_acceptance",
                "task_region_id": region_id,
                "declared_batch_ids": declared_batch_ids,
                "command_binding": "dynamic_feature_acceptance",
                "acceptance": acceptance,
                "inputs": batch_inputs,
                "outputs": [
                    {
                        "port": "check_result",
                        "direction": "output",
                        "schema": "CheckResult",
                        "required": True,
                    }
                ],
                "max_attempts": primitives.max_attempts,
            },
        },
        {
            "op": "create_node",
            "node": {
                "node_id": audit_id,
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "semantic_stage": "final_audit",
                "task_region_id": region_id,
                "declared_batch_ids": declared_batch_ids,
                "rubric": rubric,
                "inputs": [
                    *batch_inputs,
                    {
                        "port": "dynamic_feature_acceptance",
                        "direction": "input",
                        "schema": "CheckResult",
                        "required": True,
                    },
                ],
                "outputs": [
                    {
                        "port": "verification_report",
                        "direction": "output",
                        "schema": "VerificationReport",
                        "required": True,
                    }
                ],
                "max_attempts": primitives.max_attempts,
            },
        },
        {
            "op": "create_node",
            "node": {
                "node_id": gate_id,
                "kind": "final_gate",
                "role": "final_gate",
                "state": "planned",
                "task_region_id": region_id,
                "declared_batch_ids": declared_batch_ids,
                "inputs": [
                    *batch_inputs,
                    {
                        "port": "dynamic_feature_acceptance",
                        "direction": "input",
                        "schema": "CheckResult",
                        "required": True,
                    },
                    {
                        "port": "verification_report_final_audit",
                        "direction": "input",
                        "schema": "VerificationReport",
                        "required": True,
                    },
                ],
            },
        },
    ]
    for index, batch_id in enumerate(declared_batch_ids, start=1):
        source = batch_verifiers[batch_id]
        port = f"verification_report_batch_{index}"
        for target in (acceptance_id, audit_id, gate_id):
            ops.append(
                primitives.edge(
                    f"edge-{source}-passed-to-{target}-{index}",
                    source,
                    "verification_report",
                    target,
                    port,
                    ("verification_report",),
                    selector={
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "passed",
                    },
                )
            )
    ops.extend(
        [
            primitives.edge(
                f"edge-{acceptance_id}-passed-to-{audit_id}",
                acceptance_id,
                "check_result",
                audit_id,
                "dynamic_feature_acceptance",
                ("check_result",),
                selector={
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
            primitives.edge(
                f"edge-{acceptance_id}-passed-to-{gate_id}",
                acceptance_id,
                "check_result",
                gate_id,
                "dynamic_feature_acceptance",
                ("check_result",),
                selector={
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            ),
            primitives.edge(
                f"edge-{audit_id}-passed-to-{gate_id}",
                audit_id,
                "verification_report",
                gate_id,
                "verification_report_final_audit",
                ("verification_report",),
                selector={
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            ),
        ]
    )
    return ops
