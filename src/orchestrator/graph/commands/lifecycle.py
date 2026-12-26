"""Lifecycle and run-state command implementations."""

from datetime import timedelta
from typing import Any, Literal, cast

from orchestrator.config import pause_kind_for_reason

from pydantic import BaseModel, ConfigDict

from orchestrator.graph.command_types import Clock, EventFactory, IdGenerator
from orchestrator.graph.command_models import (
    AcceptRunCommand,
    CancelCommand,
    CommandInvocation,
    CompleteCommand,
    FailCommand,
    GraphCommandContext,
    PauseCommand,
    RecordHeartbeatCommand,
    ResumeCommand,
    StartCommand,
)
from orchestrator.graph.event_emission import command_rejected, typed_lease_event_payload
from orchestrator.graph.models import CompletionDecisionRecord, EventEnvelope
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import (
    FinalInvariantBlocker,
    final_invariant_blockers_for_events,
)
from orchestrator.graph.projection_queries import (
    completion_decision_passed,
    execution_attempts_view,
    leases_view,
    node_states_view,
    paused_task_builders_view,
    run_state as query_run_state,
)


RUN_LIFECYCLE_TRANSITIONS: dict[str, dict[str, str]] = {
    "accept_run": {"draft": "queued"},
    "start": {"queued": "active"},
    # resuming -> pausing settles a resume that its driver refused. Operators are
    # not offered it: the public actions are empty while a run is resuming.
    "pause": {"active": "pausing", "resuming": "pausing", "pausing": "paused"},
    # failed -> resuming is the operator reopen edge: it is only legal for a
    # human/operator actor (enforced in _apply_lifecycle_command), so a driver
    # or agent cannot silently un-fail a run. Added after the W2/W4
    # recovery_planner_no_successor false positives (2026-07-04) left runs
    # terminally failed with no kernel-legal recovery path.
    "resume": {"paused": "resuming", "resuming": "active", "failed": "resuming"},
    "cancel": {
        "queued": "cancelled",
        "active": "cancelling",
        "paused": "cancelling",
        "cancelling": "cancelled",
    },
    "complete": {"active": "completed"},
}
REOPEN_ACTOR_ROLES = {"human", "operator"}
TERMINAL_RUN_STATES = {"cancelled", "completed", "failed"}
DEFAULT_OVERSIGHT_MAX_ATTEMPTS = 3
NONTERMINAL_RUN_STATES = {
    "draft",
    "queued",
    "active",
    "pausing",
    "paused",
    "resuming",
    "cancelling",
}

GraphLifecycleAction = Literal[
    "accept_run",
    "start",
    "pause",
    "resume",
    "cancel",
    "complete",
    "fail",
    "recovery_no_successor",
]

GraphContinuationDisposition = Literal[
    "reject",
    "apply_resume",
    "rearm_physical",
    "retry_finalization",
    "noop",
]

CLARIFICATION_PAUSE_REASONS = frozenset(
    {
        "awaiting_user_input",
        "awaiting_clarification",
    }
)


class GraphContinuationIdentity(BaseModel):
    """Stable identity joining a continuation to the pause it may discharge."""

    model_config = ConfigDict(frozen=True)

    source: Literal["clarification_response", "operator"]
    request_id: str
    pause_position: int | None = None
    pause_obligation_id: str | None = None


class GraphContinuationFacts(BaseModel):
    """Canonical lifecycle and physical facts used by continuation policy."""

    model_config = ConfigDict(frozen=True)

    state: str | None
    observed_graph_position: int | None = None
    pause_reason: str | None = None
    pause_error: str | None = None
    pause_position: int | None = None
    pause_obligation_id: str | None = None
    pause_edge_position: int | None = None
    pause_receipt_position: int | None = None
    pause_clarification_request_id: str | None = None
    accepted_resume_position: int | None = None
    resume_edge_position: int | None = None
    resume_receipt_position: int | None = None
    latest_lifecycle_position: int | None = None
    pending_clarification_pause_position: int | None = None
    pending_clarification_request_id: str | None = None
    pending_stop: bool = False
    pending_activation: bool = False
    physical_owner: bool = False
    finalization_receipt: bool = False


class GraphContinuationDecision(BaseModel):
    """Pure continuation result consumed by request and delivery coordinators."""

    model_config = ConfigDict(frozen=True)

    disposition: GraphContinuationDisposition
    identity: GraphContinuationIdentity
    expected_pause_reason: str | None = None
    expected_pause_position: int | None = None
    reason: str | None = None


def decide_graph_continuation_request(
    facts: GraphContinuationFacts,
    identity: GraphContinuationIdentity,
    *,
    operator_authorized: bool = False,
) -> GraphContinuationDecision:
    """Admit a continuation request from canonical graph evidence only."""
    if identity.source == "operator":
        lifecycle = decide_graph_lifecycle(
            facts.state or "draft",
            "resume",
            actor_role="operator" if operator_authorized else None,
        )
        if lifecycle.target_state is None:
            return GraphContinuationDecision(
                disposition="reject", identity=identity, reason=lifecycle.rejection_reason
            )
        return GraphContinuationDecision(disposition="apply_resume", identity=identity)
    if facts.pending_stop and facts.pending_clarification_pause_position is None:
        return GraphContinuationDecision(
            disposition="reject", identity=identity, reason="newer lifecycle stop is pending"
        )
    if (
        facts.state == "paused"
        and facts.pause_reason in CLARIFICATION_PAUSE_REASONS
        and facts.pause_clarification_request_id == identity.request_id
    ):
        return GraphContinuationDecision(
            disposition="apply_resume",
            identity=identity.model_copy(
                update={
                    "pause_position": facts.pause_position,
                    "pause_obligation_id": facts.pause_obligation_id,
                }
            ),
            expected_pause_reason=facts.pause_reason,
            expected_pause_position=facts.pause_position,
        )
    if (
        facts.state in {"active", "pausing"}
        and facts.pending_clarification_pause_position is not None
        and facts.pending_clarification_request_id == identity.request_id
    ):
        return GraphContinuationDecision(
            disposition="apply_resume",
            identity=identity.model_copy(
                update={
                    "pause_position": facts.pending_clarification_pause_position,
                    "pause_obligation_id": (f"signal:{facts.pending_clarification_pause_position}"),
                }
            ),
            expected_pause_reason="awaiting_user_input",
            expected_pause_position=facts.pending_clarification_pause_position,
        )
    return GraphContinuationDecision(
        disposition="reject",
        identity=identity,
        reason="automatic continuation does not own the canonical graph pause",
    )


def decide_graph_continuation_delivery(
    facts: GraphContinuationFacts,
    requested: GraphContinuationDecision,
    *,
    operator_authorized: bool = False,
) -> GraphContinuationDecision:
    """Revalidate accepted continuation intent against freshly loaded evidence."""
    if requested.disposition == "reject":
        return requested
    identity = requested.identity
    if identity.source == "clarification_response":
        if facts.pending_stop:
            return requested.model_copy(
                update={"disposition": "reject", "reason": "newer lifecycle stop is pending"}
            )
        if facts.state == "paused":
            if (
                facts.pause_reason != requested.expected_pause_reason
                or facts.pause_position != requested.expected_pause_position
                or facts.pause_obligation_id != identity.pause_obligation_id
                or facts.pause_clarification_request_id != identity.request_id
                or facts.pause_edge_position is None
                or facts.pause_receipt_position is None
            ):
                return requested.model_copy(
                    update={"disposition": "reject", "reason": "clarification pause changed"}
                )
            return requested.model_copy(update={"disposition": "apply_resume", "reason": None})
        if facts.state in {"resuming", "active"}:
            exact_applied_continuation = (
                identity.pause_obligation_id is not None
                and facts.pause_obligation_id == identity.pause_obligation_id
                and facts.pause_clarification_request_id == identity.request_id
                and facts.pause_edge_position is not None
                and facts.pause_receipt_position is not None
                and facts.accepted_resume_position is not None
                and facts.resume_edge_position is not None
                and facts.resume_receipt_position is not None
                and facts.resume_edge_position == facts.latest_lifecycle_position
            )
            if not exact_applied_continuation:
                return requested.model_copy(
                    update={
                        "disposition": "reject",
                        "reason": "clarification continuation is not canonically applicable",
                    }
                )
            return requested.model_copy(
                update={
                    "disposition": "noop" if facts.physical_owner else "rearm_physical",
                    "reason": None,
                }
            )
        return requested.model_copy(
            update={"disposition": "reject", "reason": f"graph is {facts.state}"}
        )
    lifecycle = decide_graph_lifecycle(
        facts.state or "draft",
        "resume",
        actor_role="operator" if operator_authorized else None,
    )
    if lifecycle.target_state is not None:
        return requested.model_copy(update={"disposition": "apply_resume", "reason": None})
    if facts.state in {"resuming", "active"}:
        return requested.model_copy(
            update={
                "disposition": "noop" if facts.physical_owner else "rearm_physical",
                "reason": None,
            }
        )
    if facts.state == "completed" and not facts.finalization_receipt:
        return requested.model_copy(update={"disposition": "retry_finalization", "reason": None})
    return requested.model_copy(
        update={"disposition": "reject", "reason": lifecycle.rejection_reason}
    )


class GraphLifecycleDecision(BaseModel):
    """Pure kernel decision; callers may emit facts only when a target exists."""

    model_config = ConfigDict(frozen=True)

    target_state: str | None = None
    rejection_reason: str | None = None
    blockers: tuple[FinalInvariantBlocker, ...] = ()


def decide_graph_lifecycle(
    state: str,
    action: GraphLifecycleAction,
    *,
    actor_role: str | None = None,
    required_effects_pending: bool = False,
    execution_attempts_open: bool = False,
    final_blockers: tuple[FinalInvariantBlocker, ...] = (),
) -> GraphLifecycleDecision:
    """Decide one graph lifecycle edge from canonical state and explicit facts.

    Readback uses this policy for operator command legality. Composite public
    states and in-flight signal admission are layered on top by the read view.
    """
    if action == "fail":
        if state in NONTERMINAL_RUN_STATES:
            return GraphLifecycleDecision(target_state="failed")
        return GraphLifecycleDecision(rejection_reason=f"terminal run: {state}")
    if action == "recovery_no_successor":
        if state == "active":
            return GraphLifecycleDecision(target_state="failed")
        return GraphLifecycleDecision(
            rejection_reason=f"recovery terminal failure requires active run; found {state}"
        )

    target = RUN_LIFECYCLE_TRANSITIONS[action].get(state)
    if target is None:
        reason = (
            f"terminal run: {state}"
            if state in TERMINAL_RUN_STATES
            else f"illegal transition from {state}"
        )
        return GraphLifecycleDecision(rejection_reason=reason)
    if action == "resume" and state == "failed" and actor_role not in REOPEN_ACTOR_ROLES:
        return GraphLifecycleDecision(
            rejection_reason="reopen from failed requires an operator: "
            f"actor_role must be one of {sorted(REOPEN_ACTOR_ROLES)}"
        )
    if action == "complete":
        if required_effects_pending:
            return GraphLifecycleDecision(rejection_reason="required graph effects remain pending")
        if execution_attempts_open:
            return GraphLifecycleDecision(rejection_reason="runner execution attempts remain open")
        if final_blockers:
            return GraphLifecycleDecision(
                rejection_reason="final invariant blockers remain", blockers=final_blockers
            )
    return GraphLifecycleDecision(target_state=target)


def _lifecycle_event(
    make_event: EventFactory,
    command_type: str,
    from_state: str,
    to_state: str,
    trigger: Any,
    error_detail: str | None = None,
    evidence: dict[str, Any] | None = None,
) -> EventEnvelope:
    return make_event(
        "run_lifecycle_changed",
        {
            "command_type": command_type,
            "from_state": from_state,
            "to_state": to_state,
            "trigger": trigger,
            **({"pause_kind": pause_kind_for_reason(trigger)} if to_state == "paused" else {}),
            **({"error_detail": error_detail} if error_detail is not None else {}),
            **(evidence or {}),
        },
    )


def no_successor_recovery_failure_events(
    state: str,
    make_event: EventFactory,
    *,
    node_id: str,
    patch_id: str,
    recovery_of_record_id: str,
    recovery_reason: str,
) -> list[EventEnvelope]:
    """Emit the accepted terminal recovery fact only for an active graph run."""
    decision = decide_graph_lifecycle(state, "recovery_no_successor")
    if decision.target_state is None:
        return []
    return [
        _lifecycle_event(
            make_event,
            "schedule_tick",  # Preserve the accepted history envelope.
            state,
            decision.target_state,
            "recovery_planner_no_successor",
            evidence={
                "node_id": node_id,
                "patch_id": patch_id,
                "recovery_of_record_id": recovery_of_record_id,
                "recovery_reason": recovery_reason,
            },
        )
    ]


def _apply_lifecycle_command(
    projection: GraphProjection,
    events: list[EventEnvelope],
    command_type: str,
    payload: AcceptRunCommand
    | StartCommand
    | PauseCommand
    | ResumeCommand
    | CancelCommand
    | CompleteCommand
    | FailCommand,
    context: GraphCommandContext,
    make_event: EventFactory,
    id_gen: IdGenerator,
) -> list[EventEnvelope]:
    current_state = query_run_state(projection) or "draft"
    if (
        command_type == "resume"
        and isinstance(payload, ResumeCommand)
        and payload.continuation_request_id is not None
        and context.lifecycle_stop_pending
    ):
        return [
            command_rejected(
                make_event,
                command_type,
                "newer lifecycle stop is pending",
            )
        ]
    open_attempt_states = {
        "baseline_captured",
        "submission_staged",
        "completion_witnessed",
        "recovery_requested",
    }
    execution_attempts_open = (
        any(
            attempt.state in open_attempt_states
            for attempt in execution_attempts_view(projection).values()
        )
        if command_type == "complete" and current_state == "active"
        else False
    )
    blockers = (
        tuple(final_invariant_blockers_for_events(events, projection))
        if command_type == "complete"
        and current_state == "active"
        and not context.required_effects_pending
        and not execution_attempts_open
        else ()
    )
    decision = decide_graph_lifecycle(
        current_state,
        cast(GraphLifecycleAction, command_type),
        actor_role=context.actor.role if context.actor is not None else None,
        required_effects_pending=context.required_effects_pending,
        execution_attempts_open=execution_attempts_open,
        final_blockers=blockers,
    )
    if decision.rejection_reason is not None:
        if decision.blockers:
            return [
                make_event(
                    "command_rejected",
                    {
                        "command_type": command_type,
                        "reason": decision.rejection_reason,
                        "blockers": list(decision.blockers),
                    },
                )
            ]
        return [command_rejected(make_event, command_type, decision.rejection_reason)]
    next_state = decision.target_state
    if next_state is None:
        raise ValueError("accepted graph lifecycle decision lacks target state")
    if isinstance(payload, FailCommand):
        trigger = payload.reason
    else:
        trigger = (
            payload.trigger if payload.trigger is not None else f"{command_type}_command_accepted"
        )
    output: list[EventEnvelope] = []
    if command_type == "complete" and not _has_passed_completion_decision(projection):
        if not isinstance(payload, CompleteCommand):
            raise TypeError("complete command requires CompleteCommand")
        output.append(_lifecycle_completion_decision_event(payload, make_event, id_gen))
    output.append(
        _lifecycle_event(
            make_event,
            command_type,
            current_state,
            next_state,
            trigger,
            payload.error_detail
            if isinstance(payload, PauseCommand) and next_state == "paused"
            else None,
            (
                {"lifecycle_obligation_id": payload.lifecycle_obligation_id}
                if isinstance(payload, PauseCommand) and payload.lifecycle_obligation_id
                else {
                    "continuation_request_id": payload.continuation_request_id,
                    "continuation_pause_obligation_id": (payload.continuation_pause_obligation_id),
                }
                if isinstance(payload, ResumeCommand) and payload.continuation_request_id
                else None
            ),
        )
    )
    if command_type == "cancel":
        output.extend(_cancel_active_lease_events(projection, make_event, trigger))
    if command_type == "resume" and next_state == "active":
        output.extend(
            make_event(
                "node_state_changed",
                {"node_id": node_id, "new_state": "planned", "trigger": "task_builder_resumed"},
            )
            for node_id in sorted(paused_task_builders_view(projection))
        )
    return output


def _has_passed_completion_decision(projection: GraphProjection) -> bool:
    return completion_decision_passed(projection)


def _lifecycle_completion_decision_event(
    payload: CompleteCommand,
    make_event: EventFactory,
    id_gen: IdGenerator,
) -> EventEnvelope:
    record_id = payload.completion_decision_record_id or id_gen.next_id("completion-decision")
    producer_node_id = payload.node_id or "run_lifecycle"
    record = CompletionDecisionRecord.model_validate(
        {
            "record_id": record_id,
            "record_kind": "output",
            "record_type": "completion_decision",
            "producer_node_id": producer_node_id,
            "port": "completion_decision",
            "schema": "CompletionDecision",
            "value": {"status": "passed", "blockers": []},
            "provenance": {"source": "lifecycle_complete"},
        }
    )
    return make_event(
        "output_record_accepted",
        record.model_dump(mode="json"),
    )


def _apply_record_heartbeat(
    projection: GraphProjection,
    payload: RecordHeartbeatCommand,
    clock: Clock,
    make_event: EventFactory,
) -> list[EventEnvelope]:
    lease_id = payload.lease_id
    lease = leases_view(projection).get(lease_id)
    if lease is None:
        return [command_rejected(make_event, "record_heartbeat", f"unknown lease: {lease_id}")]
    if query_run_state(projection) != "active":
        return [command_rejected(make_event, "record_heartbeat", "run_not_active")]
    if lease.state != "active":
        return [
            command_rejected(
                make_event,
                "record_heartbeat",
                f"lease_not_active:{lease.state}",
            )
        ]

    node_id = lease.node_id
    if payload.node_id is not None and payload.node_id != node_id:
        return [command_rejected(make_event, "record_heartbeat", "node_id_mismatch")]
    if not isinstance(node_id, str):
        return [command_rejected(make_event, "record_heartbeat", "lease_missing_node_id")]

    expected_generation = payload.generation
    lease_generation = lease.generation
    if (
        expected_generation is not None
        and isinstance(lease_generation, int)
        and expected_generation != lease_generation
    ):
        return [command_rejected(make_event, "record_heartbeat", "lease_generation_mismatch")]

    ttl_seconds = payload.ttl_seconds
    expires_at = (clock.now() + timedelta(seconds=ttl_seconds)).isoformat()
    heartbeat_payload: dict[str, Any] = {
        "lease_id": lease_id,
        "node_id": node_id,
        "observed_at": clock.now().isoformat(),
        "expires_at": expires_at,
    }
    if isinstance(lease_generation, int) and not isinstance(lease_generation, bool):
        heartbeat_payload["generation"] = lease_generation
    execution_id = lease.execution_id
    if isinstance(execution_id, str):
        heartbeat_payload["execution_id"] = execution_id
    return [
        make_event("heartbeat_recorded", heartbeat_payload),
        make_event("lease_renewed", typed_lease_event_payload("lease_renewed", heartbeat_payload)),
    ]


def _cancel_active_lease_events(
    projection: GraphProjection,
    make_event: EventFactory,
    trigger: Any,
) -> list[EventEnvelope]:
    output: list[EventEnvelope] = []
    for lease_id, lease in sorted(leases_view(projection).items()):
        if lease.state not in {"active", "suspended"}:
            continue
        node_id = lease.node_id
        if not isinstance(node_id, str):
            continue
        revoke_payload: dict[str, Any] = {
            "node_id": node_id,
            "lease_id": lease_id,
            "trigger": trigger,
            "reason": "run_cancelled",
        }
        generation = lease.generation
        if isinstance(generation, int) and not isinstance(generation, bool):
            revoke_payload["generation"] = generation
        execution_id = lease.execution_id
        if isinstance(execution_id, str):
            revoke_payload["execution_id"] = execution_id
        output.append(
            make_event("lease_revoked", typed_lease_event_payload("lease_revoked", revoke_payload))
        )

        node_state = node_states_view(projection).get(node_id)
        if node_state not in {"completed", "failed", "cancelled", "retired"}:
            output.append(
                make_event(
                    "node_state_changed",
                    {
                        "node_id": node_id,
                        "new_state": "cancelled",
                        "trigger": "run_cancelled",
                        "reason": "run_cancelled",
                    },
                )
            )
    return output


def _handle_lifecycle(
    projection: GraphProjection,
    events: list[EventEnvelope],
    command_type: str,
    payload: AcceptRunCommand
    | StartCommand
    | PauseCommand
    | ResumeCommand
    | CancelCommand
    | CompleteCommand
    | FailCommand,
    context: GraphCommandContext,
    make_event: EventFactory,
    id_gen: IdGenerator,
) -> list[EventEnvelope]:
    return _apply_lifecycle_command(
        projection, events, command_type, payload, context, make_event, id_gen
    )


def handle_accept_run(
    invocation: CommandInvocation,
    payload: AcceptRunCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_start(
    invocation: CommandInvocation,
    payload: StartCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_pause(
    invocation: CommandInvocation,
    payload: PauseCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_resume(
    invocation: CommandInvocation,
    payload: ResumeCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_cancel(
    invocation: CommandInvocation,
    payload: CancelCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_complete(
    invocation: CommandInvocation,
    payload: CompleteCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_fail(
    invocation: CommandInvocation,
    payload: FailCommand,
) -> list[EventEnvelope]:
    return _handle_lifecycle(
        invocation.projection,
        invocation.events,
        invocation.command_type,
        payload,
        invocation.context,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_record_heartbeat(
    invocation: CommandInvocation,
    payload: RecordHeartbeatCommand,
) -> list[EventEnvelope]:
    return _apply_record_heartbeat(
        invocation.projection,
        payload,
        invocation.clock,
        invocation.make_event,
    )


__all__ = [
    "DEFAULT_OVERSIGHT_MAX_ATTEMPTS",
    "GraphLifecycleDecision",
    "decide_graph_lifecycle",
    "no_successor_recovery_failure_events",
    "handle_accept_run",
    "handle_cancel",
    "handle_complete",
    "handle_fail",
    "handle_pause",
    "handle_record_heartbeat",
    "handle_resume",
    "handle_start",
]
