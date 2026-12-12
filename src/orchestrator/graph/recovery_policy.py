"""Shared record constructors and classifications for agent recovery."""

from __future__ import annotations

from typing import Any

from orchestrator.graph.models import FailureClass, FailureRecord, RecoveryPlanRecord


def failure_record_payload(
    *,
    node_id: str,
    phase: str,
    failure_class: FailureClass,
    error_class: str,
    retryable: bool,
    lease_id: str | None = None,
    execution_id: Any = None,
    generation: Any = None,
    reason: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "failed_node_id": node_id,
        "phase": phase,
        "failure_class": failure_class,
        "error_class": error_class,
        "retryable": retryable,
    }
    if lease_id is not None:
        value["lease_id"] = lease_id
    if isinstance(execution_id, str):
        value["execution_id"] = execution_id
    if isinstance(generation, int) and not isinstance(generation, bool):
        value["lease_generation"] = generation
    if reason is not None:
        value["reason"] = reason
    if metadata:
        value.update(metadata)
    record = FailureRecord.model_validate(
        {
            "record_id": f"failure-{node_id}-{lease_id or error_class}",
            "record_kind": "graph_record",
            "record_type": "failure_record",
            "producer_node_id": node_id,
            "port": "failure_record",
            "schema": "FailureRecord",
            "value": value,
        }
    )
    return record.model_dump(mode="json")


def recovery_plan_record_payload(
    *,
    node_id: str,
    retry_payload: dict[str, Any],
    retry_backoff_seconds: int,
    failure_class: FailureClass,
    base_snapshot_id: str | None,
    attempt_number: int,
    max_attempts: int,
    check_workspace_settled: bool = False,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "action": "retry",
        "responsible_actor": "controller",
        "graph_changes": [
            {
                "op": "set_node_state",
                "node_id": node_id,
                "state": "ready" if retry_backoff_seconds <= 0 else "blocked",
            }
        ],
        "reason": str(retry_payload.get("reason", "runtime_process_died")),
    }
    value["failure_class"] = failure_class
    if base_snapshot_id is not None:
        value["retry_base_snapshot_id"] = base_snapshot_id
    if check_workspace_settled:
        value["retry_basis"] = "check_workspace_settled"
    else:
        value["retry_basis"] = (
            "retry_backoff_only" if retry_backoff_seconds > 0 else "no_differentiating_action"
        )
    value["attempt_number"] = attempt_number
    if max_attempts > 0:
        value["max_attempts"] = max_attempts
    if retry_backoff_seconds > 0:
        value["retry_after_seconds"] = retry_backoff_seconds
        retry_not_before = retry_payload.get("retry_not_before")
        if isinstance(retry_not_before, str):
            value["retry_not_before"] = retry_not_before
    record = RecoveryPlanRecord.model_validate(
        {
            "record_id": f"recovery-plan-{node_id}-{retry_payload.get('lease_id', 'retry')}",
            "record_kind": "output",
            "record_type": "recovery_plan",
            "producer_node_id": node_id,
            "port": "recovery_plan",
            "schema": "RecoveryPlan",
            "value": value,
        }
    )
    return record.model_dump(mode="json")


def paused_recovery_plan_record_payload(
    *,
    node_id: str,
    lease_id: str,
    reason: str,
    base_snapshot_id: str | None,
    attempt_number: int,
    max_attempts: int,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "action": "pause",
        "responsible_actor": "controller",
        "graph_changes": [{"op": "set_node_state", "node_id": node_id, "state": "blocked"}],
        "reason": reason,
        "failure_class": "infrastructure_failure",
        "retry_basis": "no_differentiating_action",
        "attempt_number": attempt_number,
    }
    if base_snapshot_id is not None:
        value["retry_base_snapshot_id"] = base_snapshot_id
    if max_attempts > 0:
        value["max_attempts"] = max_attempts
    return RecoveryPlanRecord.model_validate(
        {
            "record_id": f"recovery-plan-{node_id}-{lease_id}",
            "record_kind": "output",
            "record_type": "recovery_plan",
            "producer_node_id": node_id,
            "port": "recovery_plan",
            "schema": "RecoveryPlan",
            "value": value,
        }
    ).model_dump(mode="json")


def is_rate_limit_death(reason: str) -> bool:
    normalized = reason.lower()
    return (
        "rate limit" in normalized
        or "hit rate limit" in normalized
        or "usage limit" in normalized
        or "quota" in normalized
    )


def is_non_retryable_runtime_death(reason: str) -> bool:
    return (
        reason.startswith("cache scan entries budget exceeded at ")
        or reason.startswith("cache scan bytes budget exceeded at ")
        or reason.startswith("check node missing command_definition")
        or reason.startswith("check command_definition requires ")
        or reason.startswith("check command binding ")
    )


__all__ = [
    "failure_record_payload",
    "is_non_retryable_runtime_death",
    "is_rate_limit_death",
    "paused_recovery_plan_record_payload",
    "recovery_plan_record_payload",
]
