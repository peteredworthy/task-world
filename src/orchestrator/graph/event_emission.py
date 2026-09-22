"""Low-level event payload serialization and command event construction."""

from typing import Any

from orchestrator.graph.command_types import Clock, EventFactory, IdGenerator
from orchestrator.graph.event_registry import EVENT_PAYLOAD_MODELS, validate_emitted_event_type
from orchestrator.graph.models import (
    Actor,
    ActorKind,
    EventEnvelope,
    LeaseExpiredPayload,
    LeaseGrantedPayload,
    LeaseReleasedPayload,
    LeaseRenewedPayload,
    LeaseRevokedPayload,
)


def typed_lease_event_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    model: (
        type[LeaseGrantedPayload]
        | type[LeaseRenewedPayload]
        | type[LeaseReleasedPayload]
        | type[LeaseRevokedPayload]
        | type[LeaseExpiredPayload]
        | None
    )
    if event_type == "lease_granted":
        model = LeaseGrantedPayload
    elif event_type == "lease_renewed":
        model = LeaseRenewedPayload
    elif event_type == "lease_released":
        model = LeaseReleasedPayload
    elif event_type == "lease_revoked":
        model = LeaseRevokedPayload
    elif event_type == "lease_expired":
        model = LeaseExpiredPayload
    else:
        model = None
    if model is None:
        return payload
    return model.model_validate(payload).model_dump(mode="json", exclude_none=True)


_SPARSE_EVENT_PAYLOAD_TYPES = frozenset(
    {
        "file_state_accepted",
        "file_state_rejected",
        "gatekeeper_cost_recorded",
        "gatekeeper_verdict_recorded",
        "input_bound",
        "output_record_accepted",
        "revision_created",
        "verification_failed",
        "verification_passed",
    }
)
_EXCLUDE_NONE_EVENT_PAYLOAD_TYPES = frozenset(
    {
        "agent_died",
        "agent_dispatch_requested",
        "callback_accepted",
        "callback_duplicate_returned",
        "callback_rejected_conflict",
        "callback_rejected_stale",
        "command_rejected",
        "command_recorded",
        "dead_input_detected",
        "heartbeat_recorded",
        "node_authority_changed",
        "node_created",
        "node_deferred",
        "node_ready",
        "node_retired",
        "node_state_changed",
        "plan_region_marked_suspect",
        "run_lifecycle_changed",
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runtime_retry_scheduled",
    }
)
_CACHE_COMPACT_RUNNER_EVENT_PAYLOAD_TYPES = frozenset(
    {
        "runner_baseline_recorded",
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runner_boundary_mismatch",
        "runner_recovery_requested",
        "runner_execution_finalized",
    }
)
_REDUNDANT_CACHE_CARRIER_FIELDS = {
    "cache_roots",
    "observed_cache_roots",
    "authorized_cache_roots",
    "legacy_cache_root_paths",
}


def _validate_event_serialization_policy() -> None:
    modeled_event_types = frozenset(EVENT_PAYLOAD_MODELS)
    unknown_policy_types = (
        _SPARSE_EVENT_PAYLOAD_TYPES
        | _EXCLUDE_NONE_EVENT_PAYLOAD_TYPES
        | _CACHE_COMPACT_RUNNER_EVENT_PAYLOAD_TYPES
    ) - modeled_event_types
    if unknown_policy_types:
        mismatch = ", ".join(sorted(unknown_policy_types))
        raise ValueError(f"unknown event payload serialization policy: {mismatch}")


_validate_event_serialization_policy()


def serialize_event_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize a command event payload for persistence."""

    model = EVENT_PAYLOAD_MODELS.get(event_type)
    if model is None:
        return payload
    typed = model.model_validate(payload)
    if event_type in _CACHE_COMPACT_RUNNER_EVENT_PAYLOAD_TYPES:
        return typed.model_dump(
            mode="json",
            exclude=_REDUNDANT_CACHE_CARRIER_FIELDS,
            exclude_none=True,
        )
    if event_type in _SPARSE_EVENT_PAYLOAD_TYPES:
        return typed.model_dump(mode="json", exclude_none=True, exclude_unset=True)
    if event_type in _EXCLUDE_NONE_EVENT_PAYLOAD_TYPES:
        return typed.model_dump(mode="json", exclude_none=True)
    return typed.model_dump(mode="json")


def event_factory(
    run_id: str,
    command_type: str,
    clock: Clock,
    id_gen: IdGenerator,
) -> EventFactory:
    """Create the deterministic event constructor used by command handlers."""

    def make_event(event_type: str, payload: dict[str, Any]) -> EventEnvelope:
        validate_emitted_event_type("graph_command_factory", event_type)
        typed_payload = serialize_event_payload(event_type, payload)
        return EventEnvelope(
            event_id=id_gen.next_id("event"),
            run_id=run_id,
            position=-1,
            event_type=event_type,
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            causation_id=command_type,
            timestamp=clock.now(),
            payload=typed_payload,
        )

    return make_event


def command_rejected(
    make_event: EventFactory,
    command_type: str,
    reason: str,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> EventEnvelope:
    """Build the canonical rejection event without depending on command dispatch."""

    payload: dict[str, Any] = {
        "command_type": command_type,
        "reason": reason,
    }
    if diagnostics is not None:
        payload["diagnostics"] = diagnostics
    return make_event("command_rejected", payload)


__all__ = [
    "command_rejected",
    "event_factory",
    "serialize_event_payload",
    "typed_lease_event_payload",
]
