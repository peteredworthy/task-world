"""Record/evaluation command handlers."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

from orchestrator.graph.command_types import Clock, IdGenerator
from orchestrator.graph.command_models import (
    AgentDiedCommand,
    DispatchFailedCommand,
    CommandInvocation,
    EvaluateFinalGateCommand,
    EvaluateJoinCommand,
)
from orchestrator.graph.decisions import resolve_decision_applicability
from orchestrator.graph.commands.final_gate_policy import semantic_final_gate_blockers
from orchestrator.graph.event_emission import command_rejected, typed_lease_event_payload
from orchestrator.graph.models import (
    CheckResultRecord,
    CompletionDecisionRecord,
    EventEnvelope,
    FailureClass,
    JoinResultRecord,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import final_invariant_blockers_for_events
from orchestrator.graph.projection_queries import (
    execution_attempts_view,
    node_states_view,
    run_state,
    input_bindings_for_node_view,
    leases_view,
    node_attempts_view,
    node_kinds_view,
    node_payload_view,
    non_gap_planner_completion_contract_satisfied,
    output_record_payload_view,
)
from orchestrator.graph.recovery_policy import (
    failure_record_payload,
    is_non_retryable_runtime_death,
    is_rate_limit_death,
    paused_recovery_plan_record_payload,
    recovery_plan_record_payload,
)
from orchestrator.graph.retry_policy import (
    effective_node_attempt_number,
    effective_node_max_attempts,
)


def _apply_evaluate_join(
    projection: GraphProjection,
    payload: EvaluateJoinCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    id_gen: IdGenerator,
) -> list[EventEnvelope]:
    node_id = payload.node_id
    if node_kinds_view(projection).get(node_id) != "join":
        return [command_rejected(make_event, "evaluate_join", "node is not a join")]

    source_record_ids = _join_source_record_ids(projection, node_id)
    if not source_record_ids:
        return [
            command_rejected(
                make_event,
                "evaluate_join",
                "join has no bound source records",
            )
        ]
    record_id = payload.record_id or id_gen.next_id("join-result")
    output_record = JoinResultRecord.model_validate(
        {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": "join_result",
            "producer_node_id": node_id,
            "port": "join_result",
            "schema": "JoinResult",
            "value": {
                "status": "ready",
                "source_record_ids": source_record_ids,
            },
        }
    ).model_dump(mode="json")
    return [
        make_event("output_record_accepted", output_record),
        make_event(
            "node_state_changed",
            {
                "node_id": node_id,
                "new_state": "completed",
                "trigger": "join_evaluated",
                "join_result_record_id": record_id,
            },
        ),
        *_maybe_release_lease(payload, make_event, node_id),
    ]


def _join_source_record_ids(projection: GraphProjection, node_id: str) -> list[str]:
    bindings = input_bindings_for_node_view(projection, node_id)
    output: list[str] = []
    for _, binding in sorted(bindings.items()):
        for record_id in binding.record_ids:
            if record_id not in output:
                output.append(record_id)
    return output


def _apply_evaluate_final_gate(
    projection: GraphProjection,
    events: list[EventEnvelope],
    payload: EvaluateFinalGateCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    id_gen: IdGenerator,
) -> list[EventEnvelope]:
    node_id = payload.node_id
    if node_kinds_view(projection).get(node_id) != "final_gate":
        return [
            command_rejected(
                make_event,
                "evaluate_final_gate",
                "node is not a final_gate",
            )
        ]

    blockers = final_invariant_blockers_for_events(
        events,
        projection,
        include_completion_decision=False,
    )
    blockers.extend(semantic_final_gate_blockers(projection, node_id))
    status = "blocked" if blockers else "passed"
    record_id = payload.record_id or id_gen.next_id("completion-decision")
    decision = {
        "status": status,
        "blockers": blockers,
    }
    output_record = CompletionDecisionRecord.model_validate(
        {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": "completion_decision",
            "producer_node_id": node_id,
            "port": "completion_decision",
            "schema": "CompletionDecision",
            "value": decision,
            "provenance": {"source": "final_gate_evaluated"},
        }
    ).model_dump(mode="json")
    return [
        make_event("output_record_accepted", output_record),
        make_event(
            "node_state_changed",
            {
                "node_id": node_id,
                "new_state": "completed",
                "trigger": "final_gate_evaluated",
                "completion_status": status,
                "completion_decision_record_id": record_id,
            },
        ),
        *_maybe_release_lease(payload, make_event, node_id),
    ]


def _maybe_release_lease(
    payload: EvaluateJoinCommand | EvaluateFinalGateCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    node_id: str,
) -> list[EventEnvelope]:
    lease_id = payload.lease_id
    generation = payload.lease_generation
    if lease_id is None or generation is None:
        return []
    return [
        make_event(
            "lease_released",
            typed_lease_event_payload(
                "lease_released",
                {
                    "node_id": node_id,
                    "lease_id": lease_id,
                    "generation": generation,
                },
            ),
        )
    ]


def handle_evaluate_join(
    invocation: CommandInvocation,
    payload: EvaluateJoinCommand,
) -> list[EventEnvelope]:
    return _apply_evaluate_join(
        invocation.projection,
        payload,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_evaluate_final_gate(
    invocation: CommandInvocation,
    payload: EvaluateFinalGateCommand,
) -> list[EventEnvelope]:
    return _apply_evaluate_final_gate(
        invocation.projection,
        invocation.events,
        payload,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_dispatch_failed(
    invocation: CommandInvocation,
    payload: DispatchFailedCommand,
) -> list[EventEnvelope]:
    """Settle a no-start contract failure without claiming runner death."""
    projection = invocation.projection
    make_event = invocation.make_event
    lease = leases_view(projection).get(payload.lease_id)
    reason = None
    if run_state(projection) != "active":
        reason = "run not active"
    elif lease is None:
        reason = "unknown lease"
    elif lease.state != "active":
        reason = "lease not active"
    elif lease.node_id != payload.node_id:
        reason = "node_incompatible"
    elif lease.generation != payload.lease_generation:
        reason = "generation_incompatible"
    elif lease.execution_id != payload.execution_id:
        reason = "execution_incompatible"
    elif (
        payload.execution_id in execution_attempts_view(projection)
        or node_states_view(projection).get(payload.node_id) == "running"
    ):
        reason = "execution already started"
    if reason is not None:
        return [command_rejected(make_event, "dispatch_failed", reason)]
    return [
        make_event(
            "lease_revoked",
            typed_lease_event_payload(
                "lease_revoked",
                {
                    "lease_id": payload.lease_id,
                    "node_id": payload.node_id,
                    "generation": payload.lease_generation,
                    "reason": payload.reason,
                },
            ),
        ),
        make_event(
            "output_record_accepted",
            failure_record_payload(
                node_id=payload.node_id,
                phase="dispatch",
                failure_class=(
                    "infrastructure_failure"
                    if payload.error_class
                    in {"final_audit_snapshot_drift", "final_audit_snapshot_unavailable"}
                    else "invalid_plan_failure"
                ),
                error_class=payload.error_class,
                retryable=False,
                lease_id=payload.lease_id,
                execution_id=payload.execution_id,
                generation=payload.lease_generation,
                reason=payload.reason,
            ),
        ),
        make_event(
            "node_state_changed",
            {
                "node_id": payload.node_id,
                "new_state": "failed",
                "trigger": "dispatch_failed",
                "reason": payload.reason,
            },
        ),
    ]


def apply_agent_died(
    projection: GraphProjection,
    payload: AgentDiedCommand,
    clock: Clock,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    settled_check_execution_id: str | None = None,
) -> list[EventEnvelope]:
    lease_id = payload.lease_id

    lease = leases_view(projection).get(lease_id)
    if lease is None:
        return [command_rejected(make_event, "agent_died", "unknown lease")]
    if lease.state != "active":
        return [command_rejected(make_event, "agent_died", "lease not active")]

    execution_id = payload.execution_id
    lease_execution_id = lease.execution_id
    if isinstance(lease_execution_id, str):
        # A lease with a recorded execution requires the caller to present the
        # matching execution identity — omitting it cannot revoke the lease.
        if execution_id is None:
            return [command_rejected(make_event, "agent_died", "missing execution_id")]
        if execution_id != lease_execution_id:
            return [command_rejected(make_event, "agent_died", "execution_incompatible")]

    if isinstance(lease_execution_id, str):
        attempt = execution_attempts_view(projection).get(lease_execution_id)
        if (
            attempt is not None
            and attempt.lease_id == lease_id
            and attempt.state not in {"finalized", "recovered"}
        ):
            # A durable baseline means this execution owns filesystem state.
            # Missing in-process liveness is not proof that recovery restored
            # it; only the managed recovery protocol can settle this lease.
            return [
                command_rejected(
                    make_event,
                    "agent_died",
                    "managed execution requires durable runner recovery",
                )
            ]

    node_id = str(lease.node_id)
    generation = lease.generation
    reason = payload.reason
    failure_class: FailureClass = payload.failure_class
    event_payload = {
        "lease_id": lease_id,
        "node_id": node_id,
        "generation": generation,
        "execution_id": lease_execution_id if isinstance(lease_execution_id, str) else execution_id,
        "reason": reason,
    }

    if failure_class == "invalid_plan_failure":
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="dispatch",
                    failure_class="invalid_plan_failure",
                    error_class=payload.error_class or "invalid_execution_contract",
                    retryable=False,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": "invalid_execution_contract",
                    "reason": reason,
                },
            ),
        ]

    try:
        legacy_completion_shortcut = resolve_decision_applicability(projection, node_id) is None
    except ValueError:
        legacy_completion_shortcut = False
    if legacy_completion_shortcut and non_gap_planner_completion_contract_satisfied(
        projection, node_id
    ):
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "completed",
                    "trigger": "accepted_graph_patch_before_agent_death",
                },
            ),
        ]

    if is_rate_limit_death(reason):
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="runtime",
                    failure_class=failure_class,
                    error_class="agent_rate_limited",
                    retryable=False,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": "agent_rate_limited",
                    "reason": reason,
                },
            ),
        ]

    if is_non_retryable_runtime_death(reason):
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="runtime",
                    failure_class=failure_class,
                    error_class="runtime_configuration_error",
                    retryable=False,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": "non_retryable_runtime_error",
                    "reason": reason,
                },
            ),
        ]

    declared_node_payload = node_payload_view(projection, node_id)
    max_attempts = effective_node_max_attempts(
        node_kinds_view(projection).get(node_id),
        declared_node_payload.get("max_attempts")
        if declared_node_payload is not None
        else payload.max_attempts,
    )
    if max_attempts is None:
        max_attempts = payload.max_attempts
    elif payload.max_attempts > 0:
        # A recovery caller may tighten a legacy/default budget, but can never
        # enlarge the node's durable execution budget.
        max_attempts = min(max_attempts, payload.max_attempts)
    attempt_number = effective_node_attempt_number(node_attempts_view(projection).get(node_id))
    if max_attempts > 0 and attempt_number >= max_attempts:
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="runtime",
                    failure_class=failure_class,
                    error_class="max_attempts_exhausted",
                    retryable=False,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                    metadata={"attempt_number": attempt_number, "max_attempts": max_attempts},
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": "max_attempts_exhausted",
                    "reason": reason,
                    "attempt_number": attempt_number,
                    "max_attempts": max_attempts,
                },
            ),
        ]
    if payload.recovery_exhausted:
        # The caller has exhausted its automatic-recovery budget for this node.
        # Requeuing here would hand the lease straight back to a recoverer that
        # has already said it will not act again — the state criterion 3
        # forbids.  Conclude instead: revoke, classify, fail.
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="runtime",
                    failure_class=failure_class,
                    error_class="recovery_budget_exhausted",
                    retryable=False,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                    metadata={
                        "attempt_number": attempt_number,
                        **({"max_attempts": max_attempts} if max_attempts > 0 else {}),
                    },
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": "recovery_budget_exhausted",
                    "reason": "recovery_budget_exhausted",
                    "attempt_number": attempt_number,
                    **({"max_attempts": max_attempts} if max_attempts > 0 else {}),
                },
            ),
        ]
    health_evidence = (
        output_record_payload_view(projection, payload.health_evidence_record_id)
        if payload.health_evidence_record_id is not None
        else None
    )
    has_persisted_health_evidence = (
        isinstance(health_evidence, CheckResultRecord)
        and health_evidence.value.status == "passed"
        and health_evidence.value.classification == "passed"
    )
    check_workspace_settled = (
        settled_check_execution_id is not None
        and settled_check_execution_id == lease_execution_id
        and node_kinds_view(projection).get(node_id) == "check"
    )
    if (
        payload.retry_backoff_seconds <= 0
        and not has_persisted_health_evidence
        and not check_workspace_settled
    ):
        # Recreating an identical execution immediately is not recovery.  Keep
        # the failure retryable, but require an operator/runtime recovery fact
        # before this node can be made ready again.
        return [
            make_event("agent_died", event_payload),
            make_event(
                "lease_revoked",
                typed_lease_event_payload(
                    "lease_revoked",
                    {
                        "lease_id": lease_id,
                        "node_id": node_id,
                        "generation": generation,
                        "reason": reason,
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                failure_record_payload(
                    node_id=node_id,
                    phase="runtime",
                    failure_class=failure_class,
                    error_class="runtime_death_recovery_required",
                    retryable=True,
                    lease_id=lease_id,
                    execution_id=event_payload.get("execution_id"),
                    generation=generation,
                    reason=reason,
                    metadata={
                        "attempt_number": attempt_number,
                        **({"max_attempts": max_attempts} if max_attempts > 0 else {}),
                    },
                ),
            ),
            make_event(
                "output_record_accepted",
                paused_recovery_plan_record_payload(
                    node_id=node_id,
                    lease_id=lease_id,
                    reason=reason,
                    base_snapshot_id=lease.base_snapshot_id,
                    attempt_number=attempt_number,
                    max_attempts=max_attempts,
                ),
            ),
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "blocked",
                    "trigger": "agent_died_recovery_required",
                    "reason": "missing_health_evidence_or_changed_recovery_action",
                    "attempt_number": attempt_number,
                },
            ),
        ]
    # V1 retry policy: runtime death before an accepted boundary requeues the
    # same executable node. No new retry node is created until output/file-state
    # acceptance semantics exist in the graph runtime slice.
    retry_backoff_seconds = payload.retry_backoff_seconds
    retry_payload: dict[str, Any] = {
        "node_id": node_id,
        "lease_id": lease_id,
        "generation": generation,
        "policy": "v1_requeue_same_node_after_agent_death",
        "reason": reason,
    }
    if has_persisted_health_evidence and payload.health_evidence_record_id is not None:
        retry_payload["health_evidence_record_id"] = payload.health_evidence_record_id
    next_attempt_number = attempt_number + 1
    node_state_payload = {
        "node_id": node_id,
        "new_state": "ready",
        "trigger": "agent_died_retry_scheduled",
        "attempt_number": next_attempt_number,
    }
    if retry_backoff_seconds > 0:
        retry_not_before = (clock.now() + timedelta(seconds=retry_backoff_seconds)).isoformat()
        retry_payload["retry_after_seconds"] = retry_backoff_seconds
        retry_payload["retry_not_before"] = retry_not_before
        node_state_payload = {
            "node_id": node_id,
            "new_state": "blocked",
            "trigger": "agent_died_retry_backoff_scheduled",
            "retry_not_before": retry_not_before,
            "attempt_number": next_attempt_number,
        }
    return [
        make_event("agent_died", event_payload),
        make_event(
            "lease_revoked",
            typed_lease_event_payload(
                "lease_revoked",
                {
                    "lease_id": lease_id,
                    "node_id": node_id,
                    "generation": generation,
                    "reason": reason,
                },
            ),
        ),
        make_event(
            "output_record_accepted",
            failure_record_payload(
                node_id=node_id,
                phase="runtime",
                failure_class=failure_class,
                error_class="runtime_death_retry_scheduled",
                retryable=True,
                lease_id=lease_id,
                execution_id=event_payload.get("execution_id"),
                generation=generation,
                reason=reason,
                metadata={
                    "attempt_number": attempt_number,
                    **({"max_attempts": max_attempts} if max_attempts > 0 else {}),
                },
            ),
        ),
        make_event(
            "runtime_retry_scheduled",
            retry_payload,
        ),
        make_event(
            "output_record_accepted",
            recovery_plan_record_payload(
                node_id=node_id,
                retry_payload=retry_payload,
                retry_backoff_seconds=retry_backoff_seconds,
                failure_class=failure_class,
                base_snapshot_id=lease.base_snapshot_id,
                attempt_number=next_attempt_number,
                max_attempts=max_attempts,
                check_workspace_settled=check_workspace_settled,
            ),
        ),
        make_event(
            "node_state_changed",
            node_state_payload,
        ),
    ]


def handle_agent_died(
    invocation: CommandInvocation,
    payload: AgentDiedCommand,
) -> list[EventEnvelope]:
    return apply_agent_died(
        invocation.projection,
        payload,
        invocation.clock,
        invocation.make_event,
        settled_check_execution_id=invocation.context.settled_check_execution_id,
    )


__all__ = [
    "handle_agent_died",
    "handle_dispatch_failed",
    "handle_evaluate_final_gate",
    "handle_evaluate_join",
]
