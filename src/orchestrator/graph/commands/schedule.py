"""Seeding, scheduling, reconciliation, and repair command handlers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, cast

from pydantic import ValidationError

from orchestrator.graph.reliable_plan_evaluation import ReliablePlanAssignmentCarrier
from orchestrator.graph.commands.callbacks import (
    claim_from_dict,
    is_check_result_record_payload,
    is_verification_report_record_payload,
    is_chain_planner,
    resource_claim_payload,
    session_carryover_record_id,
)
from orchestrator.graph._error_rendering import safe_exception_reason
from orchestrator.graph.command_models import (
    CommandInvocation,
    ReconcileCommand,
    ScheduleTickCommand,
    SeedCompiledEventsCommand,
)
from orchestrator.graph.command_types import Clock, IdGenerator
from orchestrator.graph.commands.lifecycle import no_successor_recovery_failure_events
from orchestrator.graph.event_emission import command_rejected, typed_lease_event_payload
from orchestrator.graph.models import (
    RoutineSnapshotRecord,
    CandidateRecord,
    CheckResultRecord,
    EdgeProjection,
    EventEnvelope,
    LeaseProjection,
    NodeCreatedPayload,
    PlannerSessionStateChangedPayload,
    VerificationReportRecord,
    VerificationResultProjection,
    normalize_record_selector,
    record_selector_matches,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import reduce_event
from orchestrator.graph.recovery_policy import failure_record_payload
from orchestrator.graph.projection_queries import (
    accepted_no_successor_patches_by_node_view,
    accepted_output_records_by_node_port_view,
    accepted_record_summaries_by_id_view,
    cache_authority_binding,
    cache_authority_is_new_format,
    check_results_view,
    edges_view,
    execution_attempts_view,
    failed_verification_candidate_ids_view,
    failed_verification_results_by_record_id_view,
    file_state_records_view,
    input_bindings_view,
    input_bindings_for_node_view,
    last_deferred_reasons_view,
    latest_routine_snapshot_record,
    leases_view,
    node_command_definitions_view,
    node_base_snapshot_selections_view,
    node_cache_authority_hash,
    node_creation_positions_view,
    node_failed_candidates_view,
    node_gate_decisions_view,
    node_kinds_view,
    node_pending_appeals_view,
    node_payload_view,
    node_preconditions_view,
    node_resource_claims_view,
    node_roles_view,
    node_states_view,
    node_task_regions_view,
    passed_verification_candidate_ids_view,
    passed_verification_results_by_record_id_view,
    planner_sessions_view,
    ready_nodes_view,
    recovery_blockers_by_node_view,
    recovery_nodes_by_record_id_view,
    retry_not_before_by_node_view,
    output_record_payload_view,
    run_state as query_run_state,
    task_candidates_view,
    task_region_snapshot_authority_view,
    task_states_view,
    task_units_view,
    task_builder_workspace_owners_view,
    verifier_verdicts_view,
)
from orchestrator.graph.scheduler import (
    InputEdgeInfo,
    NodeScheduleInfo,
    ResourceClaim,
    evaluate_readiness,
    schedule,
)


def handle_seed_compiled_events(
    invocation: CommandInvocation,
    payload: SeedCompiledEventsCommand,
) -> list[EventEnvelope]:
    return _apply_seed_compiled_events(
        invocation.projection,
        payload,
        invocation.context.run_id,
        invocation.make_event,
    )


def handle_schedule_tick(
    invocation: CommandInvocation,
    payload: ScheduleTickCommand,
) -> list[EventEnvelope]:
    if invocation.context.lifecycle_stop_pending:
        return []
    return _apply_schedule_tick(
        invocation.projection,
        invocation.events,
        payload,
        invocation.context.current_graph_position,
        invocation.clock,
        invocation.id_gen,
        invocation.make_event,
    )


def handle_reconcile(
    invocation: CommandInvocation,
    payload: ReconcileCommand,
) -> list[EventEnvelope]:
    return _apply_reconcile(invocation.projection, payload, invocation.make_event)


def _apply_seed_compiled_events(
    projection: GraphProjection,
    payload: SeedCompiledEventsCommand,
    run_id: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    if node_states_view(projection) or edges_view(projection) or input_bindings_view(projection):
        return [command_rejected(make_event, "seed_compiled_events", "run topology already seeded")]

    compiled_events: list[EventEnvelope] = []
    try:
        for event in payload.events:
            if event.run_id != run_id:
                return [
                    command_rejected(
                        make_event,
                        "seed_compiled_events",
                        f"event run_id mismatch: {event.run_id}",
                    )
                ]
            if event.event_type not in {
                "node_created",
                "edge_created",
                "input_bound",
                "output_record_accepted",
                "task_unit_declared",
            }:
                return [
                    command_rejected(
                        make_event,
                        "seed_compiled_events",
                        f"unsupported seed event: {event.event_type}",
                    )
                ]
            if event.event_type == "node_created":
                event = event.model_copy(
                    update={
                        "payload": NodeCreatedPayload.model_validate(event.payload).model_dump(
                            mode="json"
                        )
                    }
                )
            if event.event_type == "edge_created":
                event = event.model_copy(update={"payload": _validated_edge_payload(event.payload)})
            if event.event_type == "output_record_accepted":
                event = event.model_copy(
                    update={"payload": _validated_seed_output_record_payload(event.payload)}
                )
            compiled_events.append(event)
    except (TypeError, ValueError, ValidationError) as exc:
        return [
            command_rejected(
                make_event,
                "seed_compiled_events",
                safe_exception_reason(
                    exc,
                    code="malformed_seed_event",
                    message="malformed event",
                ),
            )
        ]

    return compiled_events


def _validated_edge_payload(payload: dict[str, Any]) -> dict[str, Any]:
    edge_payload = dict(payload)
    selector = edge_payload.get("accepted_record_selector")
    if isinstance(selector, dict):
        edge_payload["accepted_record_selector"] = normalize_record_selector(selector)
    elif selector is not None:
        raise ValueError("accepted_record_selector must be an object")
    return edge_payload


def _validated_seed_output_record_payload(payload: dict[str, Any]) -> dict[str, Any]:
    record_payload = dict(payload)
    if not is_verification_report_record_payload(record_payload):
        return record_payload
    if record_payload.get("record_type") != "verification_report":
        raise ValueError("verification records require record_type=verification_report")
    record = VerificationReportRecord.model_validate(record_payload)
    return record.model_dump(mode="json")


def _apply_schedule_tick(
    projection: GraphProjection,
    events: list[EventEnvelope],
    payload: ScheduleTickCommand,
    current_graph_position: int,
    clock: Clock,
    id_gen: IdGenerator,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    if any(
        attempt.state == "recovery_requested"
        for attempt in execution_attempts_view(projection).values()
    ):
        return []
    output = _expired_lease_events(projection, clock.now(), make_event)
    expired_lease_ids = _expired_active_lease_ids(projection, clock.now())
    active_claims = [
        claim_from_dict(claim)
        for lease in leases_view(projection).values()
        if lease.state == "active" and lease.lease_id not in expired_lease_ids
        for claim in lease.resource_claims
    ]
    active_lease_node_ids = [
        str(lease.node_id)
        for lease in leases_view(projection).values()
        if lease.state == "active"
        and lease.lease_id not in expired_lease_ids
        and lease.node_id is not None
    ]
    retiring_node_ids = {
        event.payload["node_id"]
        for event in output
        if event.event_type == "node_retired" and isinstance(event.payload.get("node_id"), str)
    }
    nodes: list[NodeScheduleInfo] = []
    readied_node_ids: set[str] = set()
    resolved_base_snapshot_ids: dict[str, str] = {}
    eligible_nodes: dict[str, NodeScheduleInfo] = {}
    checkpoint_owners = task_builder_workspace_owners_view(projection)
    for node_id, node_state in node_states_view(projection).items():
        if node_id in retiring_node_ids or node_state not in {"planned", "blocked", "ready"}:
            continue
        if _unit_failure_gap(projection, node_id):
            output.extend(_retire_node_events(projection, node_id, make_event))
            continue
        if _unclosed_unit_dependency(projection, node_id):
            _append_node_deferred_if_changed(
                output, projection, node_id, "task_unit_not_closed", make_event
            )
            continue
        node = _node_schedule_info(projection, payload, node_id)
        if (
            checkpoint_owners
            and node_id not in checkpoint_owners
            and any(
                claim.scope == "repo" and claim.mode == "write" for claim in node.resource_claims
            )
        ):
            _append_node_deferred_if_changed(
                output, projection, node_id, "task_builder_owns_worktree", make_event
            )
            continue
        backoff_reason = _retry_backoff_deferred_reason(projection, node_id, clock.now())
        if backoff_reason is not None:
            _append_node_deferred_if_changed(
                output, projection, node_id, backoff_reason, make_event
            )
            continue
        readiness_node = replace(node, state="planned") if node_state == "ready" else node
        ready, reason = evaluate_readiness(
            readiness_node,
            query_run_state(projection) or "draft",
            active_lease_node_ids,
            active_claims,
        )
        if not ready:
            dead_input = _dead_input_from_readiness(node, reason)
            if (
                dead_input is not None
                and last_deferred_reasons_view(projection).get(node_id) != reason
            ):
                output.append(
                    make_event(
                        "dead_input_detected",
                        {"node_id": node_id, **dead_input, "reason": reason},
                    )
                )
            _append_node_deferred_if_changed(output, projection, node_id, reason, make_event)
            continue
        if node_state != "ready":
            output.append(make_event("node_ready", {"node_id": node_id}))
            output.append(
                make_event(
                    "node_state_changed",
                    {"node_id": node_id, "new_state": "ready", "trigger": "readiness_evaluator"},
                )
            )
            readied_node_ids.add(node_id)
        if payload.max_grants == 0:
            nodes.append(replace(node, state="ready"))
            continue
        base_snapshot_id, snapshot_deferred_reason = _base_snapshot_id_for_node(
            projection, payload, node_id
        )
        if base_snapshot_id is None:
            _append_node_deferred_if_changed(
                output, projection, node_id, snapshot_deferred_reason, make_event
            )
            continue
        projected_cache_authority_hash = cache_authority_binding(projection).hash
        node_cache_authority_hash = _cache_authority_hash_for_node(projection, node_id)
        if (cache_authority_is_new_format(projection) and node_cache_authority_hash is None) or (
            node_cache_authority_hash is not None
            and node_cache_authority_hash != projected_cache_authority_hash
        ):
            _append_node_deferred_if_changed(
                output, projection, node_id, "cache_authority_mismatch", make_event
            )
            continue
        resolved_base_snapshot_ids[node_id] = base_snapshot_id
        nodes.append(replace(node, state="ready"))
        eligible_nodes[node_id] = node
    decision = schedule(
        nodes,
        query_run_state(projection) or "draft",
        active_claims,
        current_graph_position,
        max_grants=payload.max_grants,
    )
    for node_id in decision.selected:
        claims = eligible_nodes[node_id].resource_claims
        raw_claims = node_resource_claims_view(projection).get(node_id, [])
        lease_id = payload.lease_ids.get(node_id) or id_gen.next_id("lease")
        base_snapshot_id = resolved_base_snapshot_ids[node_id]
        if node_id not in readied_node_ids:
            output.append(make_event("node_ready", {"node_id": node_id}))
        planner_session_id = _planner_session_id(projection, node_id, id_gen)
        lease_generation = _next_lease_generation(projection, node_id)
        projected_cache_authority_hash = cache_authority_binding(projection).hash
        lease_payload: dict[str, Any] = {
            "lease_id": lease_id,
            "node_id": node_id,
            "generation": lease_generation,
            "execution_id": id_gen.next_id("exec"),
            "base_snapshot_id": base_snapshot_id,
            "expires_at": (clock.now() + timedelta(seconds=payload.lease_seconds)).isoformat(),
            "resource_claims": [
                _effective_claim_payload(raw, effective)
                for raw, effective in zip(raw_claims, claims, strict=True)
            ],
        }
        if cache_authority_is_new_format(projection):
            lease_payload["cache_authority_hash"] = projected_cache_authority_hash
        if planner_session_id is not None:
            lease_payload["session_id"] = planner_session_id
        output.append(
            make_event("lease_granted", typed_lease_event_payload("lease_granted", lease_payload))
        )
        if planner_session_id is not None:
            session_payload = PlannerSessionStateChangedPayload.model_validate(
                {
                    "session_id": planner_session_id,
                    "state": "attached",
                    "node_id": node_id,
                    "lease_generation": lease_generation,
                    "carryover_record_id": session_carryover_record_id(projection, node_id),
                }
            )
            output.append(
                make_event(
                    "session_state_changed",
                    session_payload.model_dump(mode="json", exclude_none=False),
                )
            )
        output.append(
            make_event(
                "node_state_changed",
                {"node_id": node_id, "new_state": "leased", "trigger": "scheduler_grants_lease"},
            )
        )
    for node_id in decision.deferred:
        _append_node_deferred_if_changed(
            output, projection, node_id, decision.deferred_reasons[node_id], make_event
        )
    return output


def _base_snapshot_id_for_node(
    projection: GraphProjection,
    payload: ScheduleTickCommand,
    node_id: str,
) -> tuple[str | None, str]:
    """Resolve a node's semantic base snapshot to a real file-state snapshot ID."""
    selection_contract = node_base_snapshot_selections_view(projection).get(node_id)
    selection = selection_contract.get("selection") if selection_contract is not None else None
    authority = task_region_snapshot_authority_view(projection)

    if selection == "run_baseline":
        if payload.base_snapshot_id:
            return payload.base_snapshot_id, ""
        return _legacy_bound_snapshot_id(projection, node_id), "missing_run_baseline_snapshot"
    if selection == "latest_accepted":
        accepted = [
            item.accepted_snapshot
            for item in authority.values()
            if item.accepted_snapshot is not None
        ]
        if not accepted:
            return None, "missing_latest_accepted_snapshot"
        latest = max(accepted, key=lambda item: (item.position, item.candidate_id))
        return latest.snapshot_id, ""
    if selection == "accepted_region":
        region_id = selection_contract.get("region_id") if selection_contract is not None else None
        region = authority.get(region_id or "")
        if region is None or region.accepted_snapshot is None:
            return None, f"missing_accepted_region_snapshot:{region_id or 'unspecified'}"
        return region.accepted_snapshot.snapshot_id, ""
    if selection == "rejected_candidate":
        candidate_id = (
            selection_contract.get("candidate_id") if selection_contract is not None else None
        )
        for region in authority.values():
            for rejected in region.rejected_snapshots:
                if rejected.candidate_id == candidate_id:
                    return rejected.snapshot_id, ""
        return None, f"missing_rejected_candidate_snapshot:{candidate_id or 'unspecified'}"
    if selection == "candidate_under_test":
        if node_kinds_view(projection).get(node_id) == "check":
            exact_snapshot_id = _candidate_bound_check_snapshot_id(projection, node_id)
            if exact_snapshot_id is not None:
                return exact_snapshot_id, ""
        candidate_id = _bound_candidate_under_test_id(projection, node_id)
        if candidate_id is None:
            return None, "missing_candidate_under_test_binding"
        snapshot_id = _snapshot_id_for_candidate(projection, candidate_id)
        if snapshot_id is None:
            return None, f"missing_candidate_snapshot:{candidate_id}"
        return snapshot_id, ""
    if selection == "explicit_snapshot":
        snapshot_id = (
            selection_contract.get("candidate_id") if selection_contract is not None else None
        )
        if isinstance(snapshot_id, str) and snapshot_id:
            return snapshot_id, ""
        return None, "missing_explicit_continuation_snapshot"
    if payload.base_snapshot_id:
        return payload.base_snapshot_id, ""
    return _legacy_bound_snapshot_id(projection, node_id), "missing_base_snapshot"


def _legacy_bound_snapshot_id(projection: GraphProjection, node_id: str) -> str | None:
    bindings = input_bindings_for_node_view(projection, node_id)
    for port in ("base_snapshot", "root_snapshot", "routine_snapshot"):
        binding = bindings.get(port)
        record_ids = binding.record_ids if binding is not None else None
        if isinstance(record_ids, list) and record_ids:
            first_record_id = cast(list[Any], record_ids)[0]
            if isinstance(first_record_id, str) and first_record_id:
                record = file_state_records_view(projection).get(first_record_id)
                return record.snapshot_id if record is not None else first_record_id
    return None


def _bound_candidate_under_test_id(projection: GraphProjection, node_id: str) -> str | None:
    binding = input_bindings_for_node_view(projection, node_id).get("candidate_under_test")
    if binding is None or not binding.record_ids:
        return None
    record_id = binding.record_ids[0]
    record = output_record_payload_view(projection, record_id)
    if record is None:
        return record_id
    candidate_id = getattr(record, "candidate_id", None)
    return candidate_id if isinstance(candidate_id, str) else record_id


def _snapshot_id_for_candidate(projection: GraphProjection, candidate_id: str) -> str | None:
    file_states = file_state_records_view(projection)
    for candidates in task_candidates_view(projection).values():
        for candidate in candidates:
            if candidate.candidate_id != candidate_id:
                continue
            for record_id in candidate.file_state_record_ids:
                record = file_states.get(record_id)
                if record is not None and record.snapshot_id is not None and not record.compromised:
                    return record.snapshot_id
    return None


def _candidate_bound_check_snapshot_id(projection: GraphProjection, node_id: str) -> str | None:
    """Return an accepted exact snapshot only when check execution can bind to it."""
    selection = node_base_snapshot_selections_view(projection).get(node_id)
    if selection is None or selection.get("selection") != "candidate_under_test":
        return None
    binding = input_bindings_for_node_view(projection, node_id).get("candidate_under_test")
    if binding is None or len(binding.record_ids) != 1:
        return None
    candidate = output_record_payload_view(projection, binding.record_ids[0])
    if not isinstance(candidate, CandidateRecord):
        return None
    file_state_ids = set(candidate.file_state_record_ids)
    if candidate.file_state_record_id is not None:
        file_state_ids.add(candidate.file_state_record_id)
    if len(file_state_ids) != 1:
        return None
    state = file_state_records_view(projection).get(next(iter(file_state_ids)))
    if (
        state is None
        or state.compromised
        or state.snapshot_id is None
        or state.git is None
        or state.git.ref != f"refs/orchestrator/snapshots/{state.snapshot_id}"
        or state.git.commit_sha is None
        or state.git.tree_sha is None
    ):
        return None
    return state.snapshot_id


def _effective_claim_payload(raw_claim: object, effective_claim: ResourceClaim) -> dict[str, Any]:
    payload = resource_claim_payload(raw_claim)
    payload.pop("snapshot_id", None)
    if effective_claim.mode == "read" and effective_claim.snapshot_id is not None:
        payload["snapshot_id"] = effective_claim.snapshot_id
    return payload


def _live_or_snapshot_claim(claim: object, snapshot_id: str | None) -> ResourceClaim:
    parsed = claim_from_dict(claim)
    return replace(parsed, snapshot_id=snapshot_id if parsed.mode == "read" else None)


def _cache_authority_hash_for_node(projection: GraphProjection, node_id: str) -> str | None:
    return node_cache_authority_hash(projection, node_id)


def _append_node_deferred_if_changed(
    output: list[EventEnvelope],
    projection: GraphProjection,
    node_id: str,
    reason: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> None:
    if last_deferred_reasons_view(projection).get(node_id) == reason:
        return
    output.append(make_event("node_deferred", {"node_id": node_id, "reason": reason}))


def _dead_input_from_readiness(node: NodeScheduleInfo, reason: str) -> dict[str, str] | None:
    prefix = "upstream_failed:"
    if not reason.startswith(prefix):
        return None
    from_node_id = reason.removeprefix(prefix)
    for edge in node.required_edges:
        if edge.from_node_id == from_node_id:
            return {"from_node_id": from_node_id, "to_port": edge.to_port}
    return {"from_node_id": from_node_id, "to_port": ""}


def _apply_reconcile(
    projection: GraphProjection,
    payload: ReconcileCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    del payload
    run_state = query_run_state(projection)
    if run_state in {"cancelled", "completed", "failed"}:
        return [command_rejected(make_event, "reconcile", f"terminal run: {run_state}")]
    return _repair_events(projection, make_event)


def source_repair_events(
    projection: GraphProjection,
    events: list[EventEnvelope],
    source_events: list[EventEnvelope],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    accepted_records = [
        event.payload
        for event in source_events
        if event.event_type == "output_record_accepted"
        and isinstance(event.payload.get("record_id"), str)
    ]
    repair_node_ids = {
        node_id
        for event in source_events
        for node_id in (
            event.payload.get("proposed_by_node_id"),
            event.payload.get("node_id"),
        )
        if (
            event.event_type == "graph_patch_accepted"
            or (
                event.event_type == "node_state_changed"
                and event.payload.get("new_state") == "completed"
            )
        )
        and isinstance(node_id, str)
    }
    patch_or_completion = bool(repair_node_ids)
    if not accepted_records and not patch_or_completion:
        return []

    scoped_projection = _project_with_events(projection, source_events)
    active_lease_node_ids = _active_lease_node_ids(scoped_projection)
    output: list[EventEnvelope] = []
    for record in accepted_records:
        record_id = cast(str, record["record_id"])
        producer_node_id = record.get("producer_node_id") or record.get("node_id")
        if not isinstance(producer_node_id, str):
            continue
        if is_check_result_record_payload(record):
            status = _check_result_status_value(record)
            if status in {"passed", "pass", "ok"}:
                output.extend(
                    _passed_check_terminalization_events(
                        scoped_projection,
                        active_lease_node_ids,
                        make_event,
                        check_node_ids={producer_node_id},
                    )
                )
            else:
                output.extend(
                    _failed_check_recovery_events(
                        scoped_projection,
                        active_lease_node_ids,
                        make_event,
                        record_ids={record_id},
                    )
                )
            continue
        if record.get("record_kind") == "verification":
            outcome = record.get("outcome")
            value = record.get("value")
            if outcome is None and isinstance(value, dict):
                outcome = cast(dict[str, Any], value).get("outcome")
            if outcome == "passed":
                output.extend(
                    _passed_verification_terminalization_events(
                        scoped_projection,
                        active_lease_node_ids,
                        make_event,
                        record_ids={record_id},
                    )
                )
            elif outcome == "failed":
                output.extend(
                    _failed_verification_recovery_events(
                        scoped_projection,
                        active_lease_node_ids,
                        make_event,
                        record_ids={record_id},
                    )
                )
    if patch_or_completion:
        output.extend(
            _no_successor_recovery_terminal_failure_events(
                scoped_projection,
                active_lease_node_ids,
                make_event,
                recovery_node_ids=repair_node_ids,
            )
        )
    return _dedupe_repair_events(output)


def _repair_events(
    projection: GraphProjection,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    active_lease_node_ids = _active_lease_node_ids(projection)
    output: list[EventEnvelope] = []
    output.extend(_failed_check_recovery_events(projection, active_lease_node_ids, make_event))
    output.extend(
        _failed_verification_recovery_events(projection, active_lease_node_ids, make_event)
    )
    output.extend(
        _passed_verification_terminalization_events(projection, active_lease_node_ids, make_event)
    )
    output.extend(
        _passed_check_terminalization_events(projection, active_lease_node_ids, make_event)
    )
    output.extend(
        _no_successor_recovery_terminal_failure_events(
            projection, active_lease_node_ids, make_event
        )
    )
    return _dedupe_repair_events(output)


def _active_lease_node_ids(projection: GraphProjection) -> list[str]:
    return [
        str(lease.node_id)
        for lease in leases_view(projection).values()
        if lease.state == "active" and lease.node_id is not None
    ]


def _project_with_events(
    projection: GraphProjection,
    source_events: list[EventEnvelope],
) -> GraphProjection:
    output = projection
    for event in source_events:
        output = reduce_event(output, event)
    return output


def _dedupe_repair_events(repair_events: list[EventEnvelope]) -> list[EventEnvelope]:
    seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
    output: list[EventEnvelope] = []
    for event in repair_events:
        key = (
            event.event_type,
            tuple(sorted((key, repr(value)) for key, value in event.payload.items())),
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(event)
    return output


def _retry_backoff_deferred_reason(
    projection: GraphProjection,
    node_id: str,
    now: datetime,
) -> str | None:
    retry_not_before = retry_not_before_by_node_view(projection).get(node_id)
    if retry_not_before is None:
        return None
    try:
        retry_at = datetime.fromisoformat(retry_not_before)
    except ValueError:
        return None
    if retry_at <= now:
        return None
    return f"retry_backoff_until:{retry_not_before}"


def _planner_session_id(
    projection: GraphProjection,
    node_id: str,
    id_gen: IdGenerator,
) -> str | None:
    if not is_chain_planner(projection, node_id):
        return None
    session_id = planner_sessions_view(projection).get(node_id)
    if isinstance(session_id, str):
        return session_id
    return id_gen.next_id("session")


def _next_lease_generation(projection: GraphProjection, node_id: str) -> int:
    session_id = planner_sessions_view(projection).get(node_id)
    generations = [
        lease.generation
        for lease in leases_view(projection).values()
        if (lease.node_id == node_id or (session_id is not None and lease.session_id == session_id))
        and lease.generation is not None
    ]
    return max(generations, default=0) + 1


def _expired_lease_events(
    projection: GraphProjection,
    now: datetime,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    expired: list[EventEnvelope] = []
    for lease in leases_view(projection).values():
        if not _lease_is_expired(lease, now):
            continue
        node_id = lease.node_id
        expired.append(
            make_event(
                "lease_expired",
                typed_lease_event_payload(
                    "lease_expired",
                    {
                        "lease_id": lease.lease_id,
                        "node_id": node_id,
                        "generation": lease.generation,
                        "execution_id": lease.execution_id,
                        "expires_at": lease.expires_at,
                        "reason": "lease_expired_without_callback",
                    },
                ),
            )
        )
        if isinstance(node_id, str):
            expired.extend(
                [
                    make_event(
                        "output_record_accepted",
                        failure_record_payload(
                            node_id=node_id,
                            phase="runtime",
                            failure_class="infrastructure_failure",
                            error_class="lease_expired_without_callback",
                            retryable=False,
                            lease_id=lease.lease_id,
                            execution_id=lease.execution_id,
                            generation=lease.generation,
                            reason="lease_expired_without_callback",
                            metadata={"expires_at": lease.expires_at},
                        ),
                    ),
                    make_event(
                        "node_state_changed",
                        {
                            "node_id": node_id,
                            "new_state": "failed",
                            "trigger": "lease_expired_without_callback",
                            "reason": "lease_expired_without_callback",
                        },
                    ),
                ]
            )
    return expired


def _expired_active_lease_ids(projection: GraphProjection, now: datetime) -> set[str]:
    return {
        lease.lease_id
        for lease in leases_view(projection).values()
        if _lease_is_expired(lease, now)
    }


def _lease_is_expired(lease: LeaseProjection, now: datetime) -> bool:
    if lease.state != "active" or not isinstance(lease.expires_at, str):
        return False
    return datetime.fromisoformat(lease.expires_at) <= now


def _node_schedule_info(
    projection: GraphProjection,
    payload: ScheduleTickCommand,
    node_id: str,
) -> NodeScheduleInfo:
    required_edges = _required_edges_for_node(projection, node_id)
    upstream_node_ids = {edge.from_node_id for edge in required_edges}
    batch_verification_ports: dict[str, list[str]] = {}
    for edge in required_edges:
        if not edge.to_port.startswith("dependency_verification_"):
            continue
        producer = node_payload_view(projection, edge.from_node_id) or {}
        batch_id = producer.get("declared_batch_id")
        if isinstance(batch_id, str) and batch_id:
            batch_verification_ports.setdefault(batch_id, []).append(edge.to_port)
    batch_verification_ports_by_id = {
        batch_id: tuple(sorted(set(ports))) for batch_id, ports in batch_verification_ports.items()
    }
    snapshot_id = (
        _candidate_bound_check_snapshot_id(projection, node_id)
        if node_kinds_view(projection).get(node_id) == "check"
        else None
    )
    return NodeScheduleInfo(
        node_id=node_id,
        kind=node_kinds_view(projection).get(node_id, "worker"),
        state=node_states_view(projection)[node_id],
        priority=payload.priorities.get(node_id, 0),
        region_order=payload.region_order.get(node_id, 0),
        creation_position=_node_creation_position(projection, node_id),
        resource_claims=[
            _live_or_snapshot_claim(claim, snapshot_id)
            for claim in node_resource_claims_view(projection).get(node_id, [])
        ],
        required_edges=required_edges,
        satisfied_input_ports=set(input_bindings_for_node_view(projection, node_id)),
        upstream_states={
            upstream_node_id: node_states_view(projection)[upstream_node_id]
            for upstream_node_id in upstream_node_ids
            if upstream_node_id in node_states_view(projection)
        },
        upstream_kinds={
            upstream_node_id: node_kinds_view(projection)[upstream_node_id]
            for upstream_node_id in upstream_node_ids
            if upstream_node_id in node_kinds_view(projection)
        },
        upstream_pending_appeals={
            upstream_node_id
            for upstream_node_id in upstream_node_ids
            if node_pending_appeals_view(projection).get(upstream_node_id) is True
        },
        gate_decisions={
            gate_node_id: decision
            for gate_node_id, decision in node_gate_decisions_view(projection).items()
            if gate_node_id in upstream_node_ids
        },
        failed_candidate_id=node_failed_candidates_view(projection).get(node_id),
        preconditions=node_preconditions_view(projection).get(node_id, []),
        batch_verification_ports_by_id=batch_verification_ports_by_id,
        command_definition_present=node_id in node_command_definitions_view(projection),
        recovery_blocker_record_id=recovery_blockers_by_node_view(projection).get(node_id),
    )


def _node_creation_position(projection: GraphProjection, node_id: str) -> int:
    return node_creation_positions_view(projection).get(node_id, 0)


def _unclosed_unit_dependency(projection: GraphProjection, node_id: str) -> bool:
    from orchestrator.graph.commands.patches import edge_backfill_producer_node_ids

    units = task_units_view(projection)
    node = node_payload_view(projection, node_id) or {}
    is_unit_member = any(node_id in facts.unit.member_node_ids for facts in units.values())
    runwide_final = (
        node.get("kind") == "final_gate"
        or node.get("semantic_stage") in {"final_acceptance", "final_audit", "final_gate"}
        or (
            node.get("kind") == "check"
            and node.get("role") == "invariant_gate"
            and not is_unit_member
        )
    )
    if runwide_final and any(facts.unit.status != "closed" for facts in units.values()):
        return True
    for facts in units.values():
        members = set(facts.unit.member_node_ids)
        if facts.unit.status == "closed" or node_id in members:
            continue
        for edge in edges_view(projection).values():
            if edge.to_node_id != node_id or not edge.required:
                continue
            binding = input_bindings_for_node_view(projection, node_id).get(edge.to_port)
            if (
                _is_gap_planner(projection, node_id)
                and binding is not None
                and binding.edge_id == edge.edge_id
                and binding.binding_policy in {"bind_first", "never_rebind"}
                and binding.record_ids
                and all(
                    (record := output_record_payload_view(projection, record_id)) is not None
                    and record.producer_node_id not in members
                    for record_id in binding.record_ids
                )
            ):
                continue
            producers = edge_backfill_producer_node_ids(
                projection, edge.model_dump(mode="json"), edge.from_node_id
            )
            selector = edge.model_dump(mode="json").get("accepted_record_selector")
            if isinstance(selector, dict):
                selector = cast(dict[str, Any], selector)
                record_id = selector.get("record_id")
                if isinstance(record_id, str):
                    record = output_record_payload_view(projection, record_id)
                    if record is not None:
                        producers = [record.producer_node_id]
                if _is_gap_planner(projection, node_id):
                    if _failure_only_selector(selector):
                        producers = [p for p in producers if p not in facts.unit.evaluator_node_ids]
            if members.intersection(producers):
                return True
    return False


def _failure_only_selector(selector: dict[str, Any]) -> bool:
    if selector.get("record_type") == "any_of":
        options = selector.get("selectors")
        return (
            bool(options)
            and isinstance(options, list)
            and all(
                isinstance(option, dict) and _failure_only_selector(cast(dict[str, Any], option))
                for option in cast(list[Any], options)
            )
        )
    return selector.get("outcome") == "failed" or selector.get("status") in {"failed", "timeout"}


def _required_edges_for_node(projection: GraphProjection, node_id: str) -> list[InputEdgeInfo]:
    return [
        InputEdgeInfo(
            from_node_id=edge.from_node_id,
            from_port=edge.from_port,
            to_node_id=edge.to_node_id,
            to_port=edge.to_port,
            required=edge.required,
            dependency_type=edge.dependency_type,
        )
        for edge in edges_view(projection).values()
        if edge.to_node_id == node_id
    ]


def _check_result_status_value(payload: dict[str, Any]) -> str:
    status = payload.get("status")
    if isinstance(status, str):
        return status
    value = payload.get("value")
    if isinstance(value, dict):
        value_status = cast(dict[str, Any], value).get("status")
        if isinstance(value_status, str):
            return value_status
    return "unknown"


def _reliable_plan_recovery_planner_payload(
    projection: GraphProjection,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Carry sealed run authority into controller-created correction planners."""
    root = node_payload_view(projection, "root") or {}
    raw_carrier = root.get("reliable_plan_assignment_carrier")
    if not isinstance(raw_carrier, dict):
        return payload
    carrier = ReliablePlanAssignmentCarrier.model_validate(raw_carrier)
    assignment = carrier.assignment_for("successor_planner")
    return {
        **payload,
        "reliable_plan_skeleton_id": carrier.skeleton_id,
        "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
        "reliable_plan_assignment_role": "successor_planner",
        "reliable_plan_selected_runner_type": carrier.selected_runner_type,
        "runner_model_override": assignment.model,
        "profile": assignment.profile.value,
        "reliable_plan_one_horizon_authorized": root.get("reliable_plan_one_horizon_authorized"),
        "reliable_plan_remaining_horizons": root.get("reliable_plan_remaining_horizons"),
        "reliable_plan_qualification_evidence_hash": root.get(
            "reliable_plan_qualification_evidence_hash"
        ),
    }


def _recovery_planner_inputs(evidence_schema: str | None) -> list[dict[str, Any]]:
    """Declare the inputs a controller-created gap planner is bound on.

    Dispatch resolves a planner's interaction contract from its routine
    snapshot binding, and refuses a node that binds the snapshot without
    declaring it (run f6a543f9, defect 1).
    """
    evidence: dict[str, Any] = {
        "port": "verification_evidence",
        "direction": "input",
        "required": True,
    }
    if evidence_schema is not None:
        evidence["schema"] = evidence_schema
    return [
        {
            "port": "routine_snapshot",
            "direction": "input",
            "schema": "RoutineSnapshot",
            "required": True,
        },
        evidence,
    ]


def _decision_gap_planner_fields(projection: GraphProjection) -> dict[str, Any]:
    """What a decision-v1 run needs on a controller-created gap planner.

    Under decision-v1, dispatch answers a gap planner as a correction decision
    only at the `gap_planning` stage with `decision` and `classified_gap`
    outputs, as gap planners built by graph macros already declare. Without
    them the planner fails at dispatch with "unrecognized role/stage".
    """
    latest = latest_routine_snapshot_record(projection)
    record = output_record_payload_view(projection, latest.record_id) if latest else None
    if (
        not isinstance(record, RoutineSnapshotRecord)
        or record.value.agent_interaction_contract != "decision-v1"
    ):
        return {}
    return {
        "semantic_stage": "gap_planning",
        "outputs": [
            {
                "port": "decision",
                "direction": "output",
                "schema": "DecisionAnswer",
                "record_layers": ["graph_record"],
                "required": True,
            },
            {
                "port": "classified_gap",
                "direction": "output",
                "schema": "GapClassification",
                "record_layers": ["graph_record"],
                "required": True,
            },
        ],
    }


def _failed_check_recovery_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    record_ids: set[str] | None = None,
) -> list[EventEnvelope]:
    from orchestrator.graph.commands.patches import (
        input_bound_events_for_edge,
        node_created_event,
    )

    if query_run_state(projection) != "active":
        return []
    if active_lease_node_ids:
        return []
    has_pending_nodes = any(
        state in {"planned", "blocked", "ready"} for state in node_states_view(projection).values()
    )
    has_open_tasks = any(state != "accepted" for state in task_states_view(projection).values())

    routine_snapshot = _latest_routine_snapshot_record(projection)
    if routine_snapshot is None:
        return []

    output: list[EventEnvelope] = []
    for failed_check in _current_failed_check_results(projection):
        if record_ids is not None and failed_check["record_id"] not in record_ids:
            continue
        if (has_pending_nodes or not has_open_tasks) and not _retired_gap_accepts_failure(
            projection,
            failed_check["node_id"],
            "failure_record"
            if failed_check.get("record_type") == "failure_record"
            else "check_result",
            failed_check["record_id"],
        ):
            continue
        # A batch verifier that consumes this exact failed check is the
        # deterministic semantic-recovery owner.  Let it emit the joined
        # failed verification report instead of racing a second check-owned
        # gap planner into existence.
        if _failed_check_has_verification_owner(projection, failed_check):
            continue
        recovery_node_id = _failed_check_recovery_node_id(failed_check)
        if recovery_node_id in node_states_view(projection):
            continue
        if _has_existing_failed_check_recovery(projection, failed_check):
            continue
        node_id = failed_check["node_id"]
        record_id = failed_check["record_id"]
        task_region_id = failed_check.get("task_region_id", node_id)
        recovery_region_id = f"recovery-{_stable_graph_id_part(task_region_id)}"
        record_type = failed_check.get("record_type", "check_result")
        source_port = "failure_record" if record_type == "failure_record" else "check_result"
        source_schema = "FailureRecord" if record_type == "failure_record" else "CheckResult"
        selector: dict[str, Any] = {"record_type": record_type, "schema": source_schema}
        if record_type == "check_result":
            check_record = output_record_payload_view(projection, record_id)
            selector["status"] = (
                check_record.value.status
                if isinstance(check_record, CheckResultRecord)
                else "failed"
            )
        recovery_payload = _reliable_plan_recovery_planner_payload(
            projection,
            {
                "node_id": recovery_node_id,
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": recovery_region_id,
                "recovery_reason": "failed_required_check",
                "recovery_of_node_id": node_id,
                "recovery_of_record_id": record_id,
                # The contract's evidence port takes check results, not
                # failure records, so a failure record's schema is left out.
                "inputs": _recovery_planner_inputs(
                    "CheckResult" if record_type == "check_result" else None
                ),
                **_decision_gap_planner_fields(projection),
            },
        )
        output.append(
            node_created_event(
                projection,
                make_event,
                recovery_payload,
            )
        )
        recovery_edges = [
            {
                "edge_id": f"edge-{_stable_graph_id_part(record_id)}-recovery-evidence",
                "from_node_id": node_id,
                "from_port": source_port,
                "to_node_id": recovery_node_id,
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": selector,
                "metadata": {
                    "purpose": "failed_required_check_recovery",
                    "recovery_of_record_id": record_id,
                },
            },
            {
                "edge_id": f"edge-routine-snapshot-{recovery_node_id}",
                "from_node_id": routine_snapshot["producer_node_id"],
                "from_port": routine_snapshot["port"],
                "to_node_id": recovery_node_id,
                "to_port": "routine_snapshot",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "routine_snapshot",
                    "schema": "RoutineSnapshot",
                },
                "metadata": {"purpose": "failed_required_check_recovery_context"},
            },
        ]
        for edge in recovery_edges:
            if _would_create_directed_cycle(
                projection,
                cast(str, edge["from_node_id"]),
                cast(str, edge["to_node_id"]),
            ):
                continue
            output.append(make_event("edge_created", edge))
            output.extend(input_bound_events_for_edge(projection, edge, make_event))
    return output


def _failed_verification_recovery_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    record_ids: set[str] | None = None,
) -> list[EventEnvelope]:
    from orchestrator.graph.commands.patches import (
        input_bound_events_for_edge,
        node_created_event,
    )

    if query_run_state(projection) != "active":
        return []
    if active_lease_node_ids or ready_nodes_view(projection):
        return []
    has_open_tasks = any(state != "accepted" for state in task_states_view(projection).values())

    routine_snapshot = _latest_routine_snapshot_record(projection)
    if routine_snapshot is None:
        return []

    output: list[EventEnvelope] = []
    for verification in _current_failed_verification_results(projection):
        if record_ids is not None and verification["record_id"] not in record_ids:
            continue
        if not has_open_tasks and not _retired_gap_accepts_failure(
            projection, verification["node_id"], "verification_report", verification["record_id"]
        ):
            continue
        recovery_node_id = _failed_verification_recovery_node_id(verification)
        if recovery_node_id in node_states_view(projection):
            continue
        if _has_existing_failed_verification_recovery(projection, verification):
            continue
        node_id = verification["node_id"]
        record_id = verification["record_id"]
        task_region_id = verification.get("task_region_id", node_id)
        recovery_region_id = f"recovery-{_stable_graph_id_part(task_region_id)}"
        recovery_payload = _reliable_plan_recovery_planner_payload(
            projection,
            {
                "node_id": recovery_node_id,
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": recovery_region_id,
                "recovery_reason": "failed_verification",
                "recovery_of_node_id": node_id,
                "recovery_of_record_id": record_id,
                "inputs": _recovery_planner_inputs("VerificationReport"),
                **_decision_gap_planner_fields(projection),
            },
        )
        output.append(
            node_created_event(
                projection,
                make_event,
                recovery_payload,
            )
        )
        recovery_edges = [
            {
                "edge_id": f"edge-{_stable_graph_id_part(record_id)}-recovery-evidence",
                "from_node_id": node_id,
                "from_port": "verification_report",
                "to_node_id": recovery_node_id,
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
                "metadata": {
                    "purpose": "failed_verification_recovery",
                    "recovery_of_record_id": record_id,
                },
            },
            {
                "edge_id": f"edge-routine-snapshot-{recovery_node_id}",
                "from_node_id": routine_snapshot["producer_node_id"],
                "from_port": routine_snapshot["port"],
                "to_node_id": recovery_node_id,
                "to_port": "routine_snapshot",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "routine_snapshot",
                    "schema": "RoutineSnapshot",
                },
                "metadata": {"purpose": "failed_verification_recovery_context"},
            },
        ]
        for edge in recovery_edges:
            if _would_create_directed_cycle(
                projection,
                cast(str, edge["from_node_id"]),
                cast(str, edge["to_node_id"]),
            ):
                continue
            output.append(make_event("edge_created", edge))
            output.extend(input_bound_events_for_edge(projection, edge, make_event))
    return output


def _current_failed_verification_results(projection: GraphProjection) -> list[dict[str, str]]:
    passed_candidates = passed_verification_candidate_ids_view(projection)
    unit_evaluators = {
        node_id
        for facts in task_units_view(projection).values()
        for node_id in facts.unit.evaluator_node_ids
    }
    current: list[dict[str, str]] = []
    for verification in failed_verification_results_by_record_id_view(projection).values():
        verification_dict = _verification_result_dict(verification)
        if verification_dict is None:
            continue
        # A task unit revises its own worker; it never needs a recovery planner.
        if verification_dict["node_id"] in unit_evaluators:
            continue
        node = node_payload_view(projection, verification_dict["node_id"]) or {}
        if (
            node.get("semantic_stage") != "final_audit"
            and verification_dict.get("candidate_id") in passed_candidates
        ):
            continue
        if _superseded_by_later_regional_pass(projection, verification_dict):
            continue
        current.append(verification_dict)
    return current


def _superseded_by_later_regional_pass(
    projection: GraphProjection,
    verification: dict[str, Any],
) -> bool:
    """True when a later candidate in the same task region passed verification.

    Recovery never re-runs the failed candidate: a gap/recovery planner wires a
    corrective worker that produces a NEW candidate in the same region, and the
    corrective verifier grades that. The old failed verification's own
    candidate therefore never enters passed_verification_candidate_ids, so
    without this check the failure stays "current" forever — which is what let
    the recovery_planner_no_successor sweep fail runs W2/W4 after their
    repairs had already passed (incident 2026-07-04). Supersession requires a
    strictly later passing verdict (by verdict position) in the same region.
    """
    failed_region = _verification_task_region(projection, verification)
    if failed_region is None:
        return False
    failed_position = _candidate_verdict_position(projection, verification.get("candidate_id"))
    if failed_position is None:
        return False
    failed_record_id = verification.get("record_id")
    for passed in passed_verification_results_by_record_id_view(projection).values():
        passed_dict = _verification_result_dict(passed)
        if passed_dict is None:
            continue
        if passed_dict.get("record_id") == failed_record_id:
            continue
        candidate_id = passed_dict.get("candidate_id")
        verdict = verifier_verdicts_view(projection).get(candidate_id or "")
        if verdict is not None and verdict.verdict != "passed":
            # The candidate's latest verdict is a failure; not a supersession.
            continue
        if _verification_task_region(projection, passed_dict) != failed_region:
            continue
        passed_position = _candidate_verdict_position(projection, candidate_id)
        if passed_position is None:
            continue
        if passed_position > failed_position:
            return True
    return False


def _verification_task_region(
    projection: GraphProjection,
    verification: dict[str, str],
) -> str | None:
    task_region_id = verification.get("task_region_id")
    if isinstance(task_region_id, str) and task_region_id:
        return task_region_id
    node_id = verification.get("node_id")
    if isinstance(node_id, str) and node_id:
        return node_task_regions_view(projection).get(node_id)
    return None


def _verification_result_dict(
    verification: VerificationResultProjection,
) -> dict[str, str] | None:
    data = verification.model_dump(mode="json")
    if not isinstance(data.get("node_id"), str) or not isinstance(data.get("record_id"), str):
        return None
    return {key: value for key, value in data.items() if isinstance(value, str)}


def _candidate_verdict_position(
    projection: GraphProjection,
    candidate_id: str | None,
) -> int | None:
    if not isinstance(candidate_id, str) or not candidate_id:
        return None
    verdict = verifier_verdicts_view(projection).get(candidate_id)
    if verdict is None:
        return None
    return verdict.position


def _passed_verification_terminalization_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    record_ids: set[str] | None = None,
) -> list[EventEnvelope]:
    if active_lease_node_ids or ready_nodes_view(projection):
        return []

    output: list[EventEnvelope] = []
    passed_verifications = _current_passed_verification_results(projection)
    latest_passed_verification = passed_verifications[-1] if passed_verifications else None
    for verification in passed_verifications:
        if record_ids is not None and verification["record_id"] not in record_ids:
            continue
        retirable_node_ids = _unreachable_failure_branch_node_ids(
            projection,
            verification["node_id"],
        )
        if (
            verification == latest_passed_verification
            and not _verification_has_controller_owned_finalization(projection, verification)
        ):
            output.extend(
                _passed_verification_final_check_edges(
                    projection,
                    verification,
                    make_event,
                    allow_create=bool(retirable_node_ids),
                )
            )
        if not retirable_node_ids:
            continue
        for node_id in retirable_node_ids:
            output.extend(_retire_node_events(projection, node_id, make_event))
    return output


def _verification_has_controller_owned_finalization(
    projection: GraphProjection,
    verification: dict[str, str],
) -> bool:
    """Reliable-plan regions already carry their explicit acceptance and audit graph.

    The legacy terminalization sweep may synthesize a hidden-oracle check for
    unstructured graphs.  Doing that for any verifier in a reliable-plan
    skeleton incorrectly treats plan or intermediate-batch verification as the
    end of implementation and can leave a stale early check blocking the final
    gate.
    """
    node_id = verification.get("node_id")
    if not isinstance(node_id, str):
        return False
    node = node_payload_view(projection, node_id) or {}
    return isinstance(node.get("reliable_plan_skeleton_id"), str)


def _passed_check_terminalization_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    check_node_ids: set[str] | None = None,
) -> list[EventEnvelope]:
    if query_run_state(projection) != "active":
        return []
    if active_lease_node_ids or ready_nodes_view(projection):
        return []

    output: list[EventEnvelope] = []
    for check_node_id, result in sorted(check_results_view(projection).items()):
        if check_node_ids is not None and check_node_id not in check_node_ids:
            continue
        if result.status not in {"passed", "pass", "ok"}:
            continue
        for node_id in _unreachable_check_failure_branch_node_ids(projection, check_node_id):
            output.extend(_retire_node_events(projection, node_id, make_event))
    return output


def _no_successor_recovery_terminal_failure_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    recovery_node_ids: set[str] | None = None,
) -> list[EventEnvelope]:
    if active_lease_node_ids or ready_nodes_view(projection):
        return []
    if any(
        state in {"planned", "blocked", "ready", "leased", "running", "suspended"}
        for state in node_states_view(projection).values()
    ):
        return []
    if not any(state != "accepted" for state in task_states_view(projection).values()):
        return []

    terminal = _completed_no_successor_recovery(
        projection,
        recovery_node_ids=recovery_node_ids,
    )
    if terminal is None:
        return []
    if terminal.get("environment_failure") == "true":
        return []
    return no_successor_recovery_failure_events(
        query_run_state(projection) or "draft",
        make_event,
        node_id=terminal["node_id"],
        patch_id=terminal["patch_id"],
        recovery_of_record_id=terminal["recovery_of_record_id"],
        recovery_reason=terminal["recovery_reason"],
    )


def _completed_no_successor_recovery(
    projection: GraphProjection,
    *,
    recovery_node_ids: set[str] | None = None,
) -> dict[str, str] | None:
    """Find a completed recovery planner whose recovery is a genuine dead end.

    A recovery planner only counts as a dead end when ALL of the following
    hold: its latest accepted patch created no successor planner, it created
    no executable successor nodes (worker/verifier/check wired from the
    planner's outputs), and nothing downstream of the planner has since
    produced a passing verification or check. The last two guards were added
    after runs W2 (69ce4f7c) and W4 (0694df2d) were failed by this sweep on
    2026-07-04 even though their recovery patches had spawned corrective
    workers whose candidates passed verification and satisfied the final
    invariant checks — a successful recovery, misread as a dead end because
    only successor *planner* nodes were counted as continuation.
    """
    recovery_nodes = _recovery_nodes_by_record_id(projection)
    for failed in [
        *_current_failed_check_results(projection),
        *_current_failed_verification_results(projection),
    ]:
        record_id = failed["record_id"]
        for recovery in recovery_nodes.get(record_id, []):
            node_id = recovery["node_id"]
            if recovery_node_ids is not None and node_id not in recovery_node_ids:
                continue
            if node_states_view(projection).get(node_id) != "completed":
                continue
            patch_id = _accepted_no_successor_patch_id(projection, node_id)
            if patch_id is None:
                continue
            if _recovery_created_executable_successors(projection, node_id):
                continue
            if _recovery_lineage_superseded(projection, node_id):
                continue
            return {
                "node_id": node_id,
                "patch_id": patch_id,
                "recovery_of_record_id": record_id,
                "recovery_reason": recovery["recovery_reason"],
                "environment_failure": str(
                    failed.get("classification")
                    in {"environment_error", "tool_error", "tool_unavailable"}
                ).lower(),
            }
    return None


def _recovery_nodes_by_record_id(
    projection: GraphProjection,
) -> dict[str, list[dict[str, str]]]:
    return {
        record_id: [
            {
                "node_id": recovery.node_id,
                "recovery_reason": recovery.recovery_reason,
            }
            for recovery in recoveries
        ]
        for record_id, recoveries in recovery_nodes_by_record_id_view(projection).items()
    }


def _accepted_no_successor_patch_id(projection: GraphProjection, node_id: str) -> str | None:
    patch_ids = accepted_no_successor_patches_by_node_view(projection).get(node_id, [])
    return patch_ids[-1] if patch_ids else None


def _recovery_created_executable_successors(
    projection: GraphProjection,
    recovery_node_id: str,
) -> bool:
    """True when a recovery planner wired executable (non-planner) successors.

    A gap/recovery planner's accepted patch links its output records to the
    corrective work it plans (e.g. classified_gap -> worker), so an outgoing
    edge to a later-created non-planner node means the recovery produced real
    work — not a dead end — even though successor_planner_node_ids was empty.
    """
    recovery_position = node_creation_positions_view(projection).get(recovery_node_id, 0)
    for edge in edges_view(projection).values():
        if edge.from_node_id != recovery_node_id:
            continue
        to_node_id = edge.to_node_id
        if to_node_id not in node_kinds_view(projection):
            continue
        if node_kinds_view(projection).get(to_node_id) == "planner":
            continue
        if node_creation_positions_view(projection).get(to_node_id, 0) < recovery_position:
            continue
        return True
    return False


def _recovery_lineage_superseded(
    projection: GraphProjection,
    recovery_node_id: str,
) -> bool:
    """True when work downstream of a recovery planner has already passed.

    Walks the edge graph from the recovery planner and looks for a passing
    verification (whose candidate's latest verdict is still a pass) or a
    passing check result produced by any reachable node. Covers both recovery
    flavors: failed verifications (W2 shape) and failed required checks (W4
    shape), where the corrective chain is planner -> worker -> verifier.
    """
    reachable = _downstream_node_ids(projection, recovery_node_id)
    if not reachable:
        return False
    for verification in passed_verification_results_by_record_id_view(projection).values():
        if verification.node_id not in reachable:
            continue
        candidate_id = verification.candidate_id
        verdict = verifier_verdicts_view(projection).get(candidate_id or "")
        if verdict is None or verdict.verdict == "passed":
            return True
    for check_node_id, result in check_results_view(projection).items():
        if check_node_id not in reachable:
            continue
        if result.status in {"passed", "pass", "ok"}:
            return True
    return False


def _downstream_node_ids(projection: GraphProjection, start_node_id: str) -> set[str]:
    adjacency: dict[str, set[str]] = {}
    for edge in edges_view(projection).values():
        source = edge.from_node_id
        target = edge.to_node_id
        adjacency.setdefault(source, set()).add(target)
    seen: set[str] = set()
    frontier = [start_node_id]
    while frontier:
        node_id = frontier.pop()
        for neighbor in adjacency.get(node_id, set()):
            if neighbor not in seen:
                seen.add(neighbor)
                frontier.append(neighbor)
    return seen


def _passed_verification_final_check_edges(
    projection: GraphProjection,
    verification: dict[str, str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    allow_create: bool = True,
) -> list[EventEnvelope]:
    from orchestrator.graph.commands.patches import (
        input_bound_events_for_edge,
        node_created_event,
    )

    verifier_node_id = verification["node_id"]
    record_id = verification["record_id"]
    output: list[EventEnvelope] = []
    check_node_ids = _final_checks_waiting_for_verification_evidence(projection)
    if allow_create and not check_node_ids and not _has_final_invariant_check(projection):
        check_node_id = f"check-final-invariant-{_stable_graph_id_part(record_id)}"
        if _would_create_directed_cycle(projection, verifier_node_id, check_node_id):
            return output
        output.append(
            node_created_event(
                projection,
                make_event,
                {
                    "node_id": check_node_id,
                    "kind": "check",
                    "role": "invariant_gate",
                    "state": "planned",
                    "task_region_id": "final-invariant-region",
                    "command_binding": "dynamic_feature_hidden_oracle",
                    "inputs": [
                        {
                            "port": "verification_evidence",
                            "direction": "input",
                            "schema": "VerificationReport",
                            "required": True,
                        }
                    ],
                    "outputs": [
                        {
                            "port": "check_result",
                            "direction": "output",
                            "schema": "CheckResult",
                        }
                    ],
                },
            )
        )
        check_node_ids = [check_node_id]
    for check_node_id in check_node_ids:
        if _has_verification_evidence_edge(projection, verifier_node_id, check_node_id):
            continue
        edge = {
            "edge_id": (
                f"edge-{_stable_graph_id_part(record_id)}-passed-verification-final-"
                f"{_stable_graph_id_part(check_node_id)}"
            ),
            "from_node_id": verifier_node_id,
            "from_port": "verification_report",
            "to_node_id": check_node_id,
            "to_port": "verification_evidence",
            "required": True,
            "accepted_record_selector": {
                "record_type": "verification_report",
                "schema": "VerificationReport",
                "outcome": "passed",
            },
            "metadata": {
                "purpose": "passed_verification_final_invariant_recovery",
                "recovery_of_record_id": record_id,
            },
        }
        if _would_create_directed_cycle(projection, verifier_node_id, check_node_id):
            continue
        output.append(make_event("edge_created", edge))
        output.extend(input_bound_events_for_edge(projection, edge, make_event))
    return output


def _would_create_directed_cycle(
    projection: GraphProjection,
    from_node_id: str,
    to_node_id: str,
) -> bool:
    if from_node_id == to_node_id:
        return True
    adjacency: dict[str, set[str]] = {}
    for edge in edges_view(projection).values():
        source = edge.from_node_id
        target = edge.to_node_id
        adjacency.setdefault(source, set()).add(target)

    seen: set[str] = set()
    stack = [to_node_id]
    while stack:
        node_id = stack.pop()
        if node_id == from_node_id:
            return True
        if node_id in seen:
            continue
        seen.add(node_id)
        stack.extend(sorted(adjacency.get(node_id, set()), reverse=True))
    return False


def _has_final_invariant_check(projection: GraphProjection) -> bool:
    return any(
        kind == "check" and node_roles_view(projection).get(node_id) == "invariant_gate"
        for node_id, kind in node_kinds_view(projection).items()
    )


def _current_passed_verification_results(projection: GraphProjection) -> list[dict[str, str]]:
    failed_candidates = failed_verification_candidate_ids_view(projection)
    current: list[dict[str, str]] = []
    for verification in passed_verification_results_by_record_id_view(projection).values():
        verification_dict = _verification_result_dict(verification)
        if verification_dict is None:
            continue
        if verification_dict.get("candidate_id") in failed_candidates:
            continue
        current.append(verification_dict)
    return current


def _final_checks_waiting_for_verification_evidence(
    projection: GraphProjection,
) -> list[str]:
    waiting: list[str] = []
    for node_id, kind in sorted(node_kinds_view(projection).items()):
        if kind != "check":
            continue
        if node_roles_view(projection).get(node_id) != "invariant_gate":
            continue
        if node_states_view(projection).get(node_id) not in {"planned", "blocked", "ready"}:
            continue
        if "verification_evidence" in input_bindings_for_node_view(projection, node_id):
            continue
        waiting.append(node_id)
    return waiting


def _has_verification_evidence_edge(
    projection: GraphProjection,
    verifier_node_id: str,
    check_node_id: str,
) -> bool:
    for edge in edges_view(projection).values():
        if edge.from_node_id != verifier_node_id:
            continue
        if edge.from_port != "verification_report":
            continue
        if edge.to_node_id != check_node_id:
            continue
        if edge.to_port == "verification_evidence":
            return True
    return False


def _unreachable_failure_branch_node_ids(
    projection: GraphProjection,
    passed_verifier_node_id: str,
) -> list[str]:
    roots: list[str] = []
    for edge in edges_view(projection).values():
        if not _edge_accepts_source(projection, edge, passed_verifier_node_id):
            continue
        if edge.from_port != "verification_report":
            continue
        if edge.to_port not in {"verification_evidence", "verification_report"}:
            continue
        if _selector_value_match(edge, "outcome") != "failed":
            continue
        if _has_other_failure_source(projection, edge.to_node_id, passed_verifier_node_id):
            continue
        roots.append(edge.to_node_id)
    return _downstream_retirable_node_ids(projection, roots)


def _unreachable_check_failure_branch_node_ids(
    projection: GraphProjection,
    passed_check_node_id: str,
) -> list[str]:
    roots: list[str] = []
    for edge in edges_view(projection).values():
        if not _edge_accepts_source(projection, edge, passed_check_node_id):
            continue
        if edge.from_port != "check_result":
            continue
        to_node_id = edge.to_node_id
        if edge.required and not _is_gap_planner(projection, to_node_id):
            continue
        if _has_other_failure_source(projection, to_node_id, passed_check_node_id):
            continue
        roots.append(to_node_id)
    return _downstream_retirable_node_ids(projection, roots)


def _edge_accepts_source(projection: GraphProjection, edge: EdgeProjection, node_id: str) -> bool:
    if edge.from_node_id == node_id:
        return True
    if edge.from_node_id != "*":
        return False
    return (
        edge.from_node_kind is None
        or node_kinds_view(projection).get(node_id) == edge.from_node_kind
    ) and (
        edge.from_node_role is None
        or node_roles_view(projection).get(node_id) == edge.from_node_role
    )


def _retired_gap_accepts_failure(
    projection: GraphProjection, source_id: str, source_port: str, record_id: str
) -> bool:
    """A later patch can attach failure evidence to an already retired gap.

    Reconciliation must replace that continuation rather than lose the failure.
    """
    record = output_record_payload_view(projection, record_id)
    if record is None:
        return False
    payload = record.model_dump(mode="json")
    return any(
        edge.from_port == source_port
        and _edge_accepts_source(projection, edge, source_id)
        and _is_gap_planner(projection, edge.to_node_id)
        and node_states_view(projection).get(edge.to_node_id) == "retired"
        and record_selector_matches(edge.accepted_record_selector, payload)
        for edge in edges_view(projection).values()
    )


def _has_other_failure_source(
    projection: GraphProjection, node_id: str, passed_source: str
) -> bool:
    """Keep shared recovery branches until their other sources settle."""
    if not _is_gap_planner(projection, node_id):
        return False
    unit_evaluators = {
        member
        for facts in task_units_view(projection).values()
        for member in facts.unit.evaluator_node_ids
    }
    passed_verifiers = {
        item["node_id"] for item in _current_passed_verification_results(projection)
    }
    for edge in edges_view(projection).values():
        if edge.to_node_id != node_id:
            continue
        if not _edge_may_supply_failure(edge):
            continue
        sources = (
            [edge.from_node_id]
            if edge.from_node_id != "*"
            else [
                source
                for source, kind in node_kinds_view(projection).items()
                if _edge_accepts_source(projection, edge, source)
                and (
                    (edge.from_port in {"check_result", "failure_record"} and kind == "check")
                    or (edge.from_port == "verification_report" and kind == "verifier")
                )
            ]
        )
        for source in sources:
            if source == passed_source or source in unit_evaluators:
                continue
            state = node_states_view(projection).get(source)
            if state in {"cancelled", "retired"}:
                continue
            if state != "completed":
                return True
            if edge.from_port == "check_result":
                result = check_results_view(projection).get(source)
                if result is None or result.status not in {"passed", "pass", "ok"}:
                    return True
            elif source not in passed_verifiers:
                return True
    return False


def _downstream_retirable_node_ids(
    projection: GraphProjection,
    root_node_ids: list[str],
) -> list[str]:
    terminal_states = {"completed", "failed", "cancelled", "retired"}
    seen: set[str] = set()
    output: list[str] = []
    stack = list(reversed(root_node_ids))
    protected_members = {
        member_id
        for facts in task_units_view(projection).values()
        for member_id in facts.unit.member_node_ids
    }
    while stack:
        node_id = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        state = node_states_view(projection).get(node_id)
        if state in terminal_states or state is None:
            continue
        if node_id in protected_members:
            continue
        if _is_final_invariant_check(projection, node_id):
            continue
        output.append(node_id)
        downstream = [
            edge.to_node_id
            for edge in edges_view(projection).values()
            if edge.from_node_id == node_id and edge.dependency_type != "state_dependency"
        ]
        for downstream_node_id in reversed(downstream):
            stack.append(downstream_node_id)
    return output


def _is_final_invariant_check(projection: GraphProjection, node_id: str) -> bool:
    return (
        node_kinds_view(projection).get(node_id) == "check"
        and node_roles_view(projection).get(node_id) == "invariant_gate"
    )


def _is_gap_planner(projection: GraphProjection, node_id: str) -> bool:
    return (
        node_kinds_view(projection).get(node_id) == "gap_planner"
        or node_roles_view(projection).get(node_id) == "gap_planner"
    )


def _unit_failure_gap(projection: GraphProjection, node_id: str) -> bool:
    if not _is_gap_planner(projection, node_id):
        return False
    evaluators = {
        member
        for facts in task_units_view(projection).values()
        for member in facts.unit.evaluator_node_ids
    }
    failure_edges = [
        edge
        for edge in edges_view(projection).values()
        if edge.to_node_id == node_id and _edge_may_supply_failure(edge)
    ]
    return bool(failure_edges) and all(edge.from_node_id in evaluators for edge in failure_edges)


def _edge_may_supply_failure(edge: EdgeProjection) -> bool:
    terminal = {"check_result": "status", "verification_report": "outcome"}.get(edge.from_port)
    if terminal is None and edge.from_port != "failure_record":
        return False

    def can_match(selector: Any) -> bool:
        if selector is None:
            return True
        if not isinstance(selector, dict):
            return True
        typed_selector = cast(dict[str, Any], selector)
        if typed_selector.get("record_type") == "any_of":
            options = typed_selector.get("selectors")
            return not isinstance(options, list) or any(
                can_match(option) for option in cast(list[Any], options)
            )
        if typed_selector.get("record_type") != edge.from_port:
            return False
        return terminal is None or typed_selector.get(terminal) != "passed"

    return can_match(edge.accepted_record_selector)


def _selector_value_match(edge: EdgeProjection, key: str) -> Any:
    selector = edge.accepted_record_selector
    if not isinstance(selector, dict):
        return None
    options = selector.get("selectors")
    if selector.get("record_type") == "any_of" and isinstance(options, list):
        matches = {
            value
            for option in cast(list[Any], options)
            if isinstance(option, dict)
            and (value := _selector_terminal_value(cast(dict[str, Any], option), key)) is not None
        }
        return next(iter(matches)) if len(matches) == 1 else None
    return _selector_terminal_value(selector, key)


def _selector_terminal_value(selector: dict[str, Any], key: str) -> Any:
    record_type = selector.get("record_type")
    if record_type == "verification_report" and key == "outcome":
        return selector.get("outcome")
    if record_type == "check_result" and key == "status":
        return selector.get("status")
    if record_type == "gap_classification" and key == "classification":
        return selector.get("classification")
    return None


def _retire_node_events(
    projection: GraphProjection,
    node_id: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    if any(node_id in facts.unit.member_node_ids for facts in task_units_view(projection).values()):
        return []
    if node_states_view(projection).get(node_id) in {"completed", "failed", "cancelled", "retired"}:
        return []
    return [
        make_event(
            "node_retired",
            {
                "node_id": node_id,
                "reason": "unreachable_after_passed_terminal_evidence",
            },
        ),
        make_event(
            "node_state_changed",
            {
                "node_id": node_id,
                "new_state": "retired",
                "trigger": "passed_terminal_evidence_recovery",
            },
        ),
    ]


def _has_existing_failed_verification_recovery(
    projection: GraphProjection,
    verification: dict[str, str],
) -> bool:
    node_id = verification["node_id"]
    record = output_record_payload_view(projection, verification["record_id"])
    for edge in edges_view(projection).values():
        if not _edge_accepts_source(projection, edge, node_id):
            continue
        if edge.from_port != "verification_report":
            continue
        if edge.to_port not in {
            "verification_evidence",
            "verification_report",
            "check_result",
        }:
            continue
        to_node_id = edge.to_node_id
        if node_states_view(projection).get(to_node_id) in {"cancelled", "failed", "retired"}:
            continue
        if record is not None and not record_selector_matches(
            edge.accepted_record_selector, record.model_dump(mode="json")
        ):
            continue
        if _is_gap_planner(projection, to_node_id):
            return True
    return False


def _current_failed_check_results(projection: GraphProjection) -> list[dict[str, str]]:
    failed: list[dict[str, str]] = []
    for node_id, result in sorted(check_results_view(projection).items()):
        status = result.status
        if status in {"passed", "pass", "ok"}:
            continue
        record_id = result.record_id
        if not isinstance(record_id, str) or not record_id:
            continue
        check_result = {"node_id": node_id, "record_id": record_id}
        classification = result.classification
        if isinstance(classification, str) and classification:
            check_result["classification"] = classification
        task_region_id = result.task_region_id
        if isinstance(task_region_id, str) and task_region_id:
            check_result["task_region_id"] = task_region_id
        failed.append(check_result)
    for node_id, ports in sorted(accepted_output_records_by_node_port_view(projection).items()):
        if node_kinds_view(projection).get(node_id) != "check":
            continue
        if node_states_view(projection).get(node_id) in {"cancelled", "retired"}:
            continue
        if node_id in check_results_view(projection):
            continue
        for accepted_record in ports.get("failure_record", []):
            record_id = accepted_record.get("record_id")
            payload = accepted_record.get("payload")
            if not record_id:
                continue
            if not payload:
                continue
            payload_data = payload.model_dump(mode="json")
            check_result = {
                "node_id": node_id,
                "record_id": record_id,
                "record_type": "failure_record",
            }
            task_region_id = payload_data.get("task_region_id")
            if not isinstance(task_region_id, str) or not task_region_id:
                task_region_id = node_task_regions_view(projection).get(node_id)
            if isinstance(task_region_id, str) and task_region_id:
                check_result["task_region_id"] = task_region_id
            failed.append(check_result)
    # A task unit revises its own worker; it never needs a recovery planner.
    unit_evaluators = {
        node_id
        for facts in task_units_view(projection).values()
        for node_id in facts.unit.evaluator_node_ids
    }
    return [result for result in failed if result["node_id"] not in unit_evaluators]


def _has_existing_failed_check_recovery(
    projection: GraphProjection,
    failed_check: dict[str, str],
) -> bool:
    node_id = failed_check["node_id"]
    record = output_record_payload_view(projection, failed_check["record_id"])
    source_port = (
        "failure_record" if failed_check.get("record_type") == "failure_record" else "check_result"
    )
    for edge in edges_view(projection).values():
        if not _edge_accepts_source(projection, edge, node_id):
            continue
        if edge.from_port != source_port:
            continue
        if edge.to_port != "verification_evidence":
            continue
        to_node_id = edge.to_node_id
        if node_states_view(projection).get(to_node_id) in {"cancelled", "failed", "retired"}:
            continue
        if record is not None and not record_selector_matches(
            edge.accepted_record_selector, record.model_dump(mode="json")
        ):
            continue
        if _is_gap_planner(projection, to_node_id):
            return True
    return False


def _failed_check_has_verification_owner(
    projection: GraphProjection,
    failed_check: dict[str, str],
) -> bool:
    """Whether an exact live verifier is already responsible for this check."""
    record = output_record_payload_view(projection, failed_check["record_id"])
    if not isinstance(record, CheckResultRecord):
        return False
    record_payload = record.model_dump(mode="json")
    for edge in edges_view(projection).values():
        if (
            edge.from_node_id != failed_check["node_id"]
            or edge.from_port != "check_result"
            or node_kinds_view(projection).get(edge.to_node_id) != "verifier"
            or node_states_view(projection).get(edge.to_node_id)
            in {"cancelled", "failed", "retired"}
            or not record_selector_matches(edge.accepted_record_selector, record_payload)
        ):
            continue
        candidate_binding = input_bindings_for_node_view(projection, edge.to_node_id).get(
            "candidate_under_test"
        )
        verifier_payload = node_payload_view(projection, edge.to_node_id) or {}
        if verifier_payload.get("candidate_id") == record.candidate_id or (
            candidate_binding is not None and record.candidate_id in candidate_binding.record_ids
        ):
            return True
    return False


def _latest_routine_snapshot_record(projection: GraphProjection) -> dict[str, str] | None:
    record = latest_routine_snapshot_record(projection)
    if record is not None:
        return {
            "record_id": record.record_id,
            "producer_node_id": record.producer_node_id,
            "port": record.port,
        }
    latest: dict[str, str] | None = None
    for summary in accepted_record_summaries_by_id_view(projection).values():
        record_id = summary.get("record_id")
        producer_node_id = summary.get("producer_node_id")
        port = summary.get("producer_port")
        if not all(
            isinstance(value, str) and value for value in (record_id, producer_node_id, port)
        ):
            continue
        is_routine_snapshot = (
            summary.get("record_type") == "routine_snapshot"
            or summary.get("record_kind") == "routine_snapshot"
            or summary.get("schema") == "RoutineSnapshot"
            or (producer_node_id == "routine-snapshot" and port in {"snapshot", "routine_snapshot"})
        )
        if not is_routine_snapshot:
            continue
        latest = {
            "record_id": cast(str, record_id),
            "producer_node_id": cast(str, producer_node_id),
            "port": cast(str, port),
        }
    return latest


def _failed_check_recovery_node_id(check_result: dict[str, str]) -> str:
    return f"planner-recover-{_stable_graph_id_part(check_result['record_id'])}"


def _failed_verification_recovery_node_id(verification: dict[str, str]) -> str:
    return f"planner-recover-{_stable_graph_id_part(verification['record_id'])}"


def _stable_graph_id_part(value: str) -> str:
    chars = [
        char.lower() if char.isalnum() or char in {"-", "_", "."} else "-" for char in value.strip()
    ]
    normalized = "".join(chars).strip("-")
    return normalized or "unknown"


__all__ = [
    "handle_reconcile",
    "handle_seed_compiled_events",
    "handle_schedule_tick",
]
