"""Seeding, scheduling, reconciliation, and repair command handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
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
from orchestrator.graph.contracts import DEFAULT_NODE_CONTRACTS
from orchestrator.graph.commands.lifecycle import no_successor_recovery_failure_events
from orchestrator.graph.commands.final_gate_policy import authoritative_final_acceptance_snapshot
from orchestrator.graph.decision_support import (
    DecisionContractResolutionError,
    resolve_decision_applicability,
)
from orchestrator.graph.event_emission import command_rejected, typed_lease_event_payload
from orchestrator.graph.final_audit_evidence import final_audit_check_candidate_id
from orchestrator.graph.models import (
    RoutineSnapshotRecord,
    CandidateRecord,
    CheckResultRecord,
    GapClassificationRecord,
    EdgeProjection,
    EventEnvelope,
    FileStateRecord,
    LeaseProjection,
    NodeCreatedPayload,
    PlannerSessionStateChangedPayload,
    VerificationReportRecord,
    VerificationResultProjection,
    normalize_record_selector,
    record_selector_matches,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import final_audit_failure_resolved, reduce_event
from orchestrator.graph.recovery_policy import failure_record_payload
from orchestrator.graph.semantic_applicability import correction_superseded_task_region_id
from orchestrator.graph.projection_queries import (
    EvidenceClosureError,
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
    latest_accepted_snapshot_id,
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
    output_record_payloads_by_type_view,
    run_state as query_run_state,
    task_region_snapshot_authority_view,
    task_states_view,
    TaskUnitFacts,
    task_units_view,
    task_builder_workspace_owners_view,
    verifier_verdicts_view,
)
from orchestrator.graph.verification_decision import resolve_verification_decision_context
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
        runner_start_blocker=invocation.context.runner_start_blocker,
    )


def handle_reconcile(
    invocation: CommandInvocation,
    payload: ReconcileCommand,
) -> list[EventEnvelope]:
    return _apply_reconcile(invocation.projection, payload, invocation.make_event, invocation.clock)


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
    *,
    runner_start_blocker: str | None = None,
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
    final_audit_deferred = False
    resolved_base_snapshot_ids: dict[str, str] = {}
    eligible_nodes: dict[str, NodeScheduleInfo] = {}
    checkpoint_owners = task_builder_workspace_owners_view(projection)
    # A scheduling command reads one immutable projection. Build these views
    # once for the entire tick: rebuilding all edges inside every open unit
    # for every candidate node grows quadratically on real shipped routines.
    units = task_units_view(projection)
    incoming_edges: dict[str, list[EdgeProjection]] = {}
    for edge in edges_view(projection).values():
        incoming_edges.setdefault(edge.to_node_id, []).append(edge)
    for node_id, node_state in node_states_view(projection).items():
        if node_id in retiring_node_ids or node_state not in {"planned", "blocked", "ready"}:
            continue
        node_payload = node_payload_view(projection, node_id) or {}
        is_final_audit = (
            node_payload.get("kind") == "verifier"
            and node_payload.get("semantic_stage") == "final_audit"
        )

        def defer(reason: str) -> None:
            nonlocal final_audit_deferred
            if is_final_audit:
                final_audit_deferred = True
                if node_state == "ready":
                    output.append(
                        make_event(
                            "node_state_changed",
                            {
                                "node_id": node_id,
                                "new_state": "blocked",
                                "trigger": "final_audit_admission_deferred",
                                "reason": reason,
                            },
                        )
                    )
            _append_node_deferred_if_changed(output, projection, node_id, reason, make_event)

        if _unit_failure_gap(projection, node_id):
            output.extend(_retire_node_events(projection, node_id, make_event))
            continue
        node_edges = incoming_edges.get(node_id, [])
        if _unclosed_unit_dependency(projection, node_id, units, node_edges):
            defer("task_unit_not_closed")
            continue
        node = _node_schedule_info(projection, payload, node_id, node_edges)
        if (
            checkpoint_owners
            and node_id not in checkpoint_owners
            and any(
                claim.scope == "repo" and claim.mode == "write" for claim in node.resource_claims
            )
        ):
            defer("task_builder_owns_worktree")
            continue
        backoff_reason = _retry_backoff_deferred_reason(projection, node_id, clock.now())
        if backoff_reason is not None:
            defer(backoff_reason)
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
            defer(reason)
            continue
        audit_base_snapshot_id: str | None = None
        if is_final_audit:
            admission_reason = _final_audit_admission_error(projection, node_id)
            if admission_reason is None:
                audit_base_snapshot_id, admission_reason = resolve_node_base_snapshot(
                    projection, payload, node_id
                )
            if admission_reason:
                defer(admission_reason)
                continue
            # A zero-grant tick still records readiness. Do not mark an audit
            # ready while its cache authority already makes it ineligible.
            projected_cache_hash = cache_authority_binding(projection).hash
            node_cache_hash = _cache_authority_hash_for_node(projection, node_id)
            if (cache_authority_is_new_format(projection) and node_cache_hash is None) or (
                node_cache_hash is not None and node_cache_hash != projected_cache_hash
            ):
                defer("cache_authority_mismatch")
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
        if runner_start_blocker is not None:
            contract = DEFAULT_NODE_CONTRACTS.contract_for(
                str(node_payload["kind"]), node_payload.get("role")
            )
            if contract is None or contract.handler_type not in {
                "controller",
                "deterministic_command",
            }:
                _append_node_deferred_if_changed(
                    output, projection, node_id, runner_start_blocker, make_event
                )
                continue
        if is_final_audit:
            base_snapshot_id = audit_base_snapshot_id
            snapshot_deferred_reason = "missing_or_inconsistent_final_audit_snapshot_evidence"
        else:
            base_snapshot_id, snapshot_deferred_reason = resolve_node_base_snapshot(
                projection, payload, node_id
            )
        if base_snapshot_id is None:
            defer(snapshot_deferred_reason)
            continue
        projected_cache_authority_hash = cache_authority_binding(projection).hash
        node_cache_authority_hash = _cache_authority_hash_for_node(projection, node_id)
        if (cache_authority_is_new_format(projection) and node_cache_authority_hash is None) or (
            node_cache_authority_hash is not None
            and node_cache_authority_hash != projected_cache_authority_hash
        ):
            defer("cache_authority_mismatch")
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
    if final_audit_deferred:
        # A deferred audit is still schedulable topology, so the driver may
        # not enter its quiescent reconcile branch. Repair unrelated failed
        # verifications after applying this tick's readiness and lease facts.
        projected = _project_with_events(projection, output)
        active_node_ids = _active_lease_node_ids(projected)
        output.extend(
            _failed_check_recovery_events(projected, active_node_ids, make_event, now=clock.now())
        )
        output.extend(_failed_verification_recovery_events(projected, active_node_ids, make_event))
    return output


def resolve_node_base_snapshot(
    projection: GraphProjection,
    payload: ScheduleTickCommand,
    node_id: str,
) -> tuple[str | None, str]:
    """Resolve a node's base snapshot or return its deferral reason."""
    node = node_payload_view(projection, node_id) or {}
    if node.get("kind") == "check" and node.get("semantic_stage") == "final_acceptance":
        try:
            file_state, _report = authoritative_final_acceptance_snapshot(projection, node_id)
            snapshot_id = file_state.snapshot_id
            if not snapshot_id:
                raise ValueError("missing final acceptance snapshot identity")
        except ValueError:
            return None, "missing_or_inconsistent_final_acceptance_snapshot_evidence"

        selection = node_base_snapshot_selections_view(projection).get(node_id)
        if selection is not None and selection.get("selection") is not None:
            selected, reason = _configured_base_snapshot_id_for_node(projection, payload, node_id)
            if selected is None:
                return None, reason
            if selected != snapshot_id:
                return None, "final_acceptance_snapshot_selection_conflicts_with_evidence"
        return snapshot_id, ""

    if node.get("kind") != "verifier" or node.get("semantic_stage") != "final_audit":
        return _configured_base_snapshot_id_for_node(projection, payload, node_id)

    inputs = node.get("inputs")
    check_ports: set[str] = set()
    if isinstance(inputs, list):
        for item in cast(list[Any], inputs):
            if isinstance(item, dict):
                declaration = cast(dict[str, Any], item)
                port = declaration.get("port")
                if (
                    isinstance(port, str)
                    and _is_final_audit_check_port(port)
                    and declaration.get("required") is not False
                ):
                    check_ports.add(port)
    check_ports.update(
        edge.to_port
        for edge in edges_view(projection).values()
        if edge.to_node_id == node_id and edge.required and _is_final_audit_check_port(edge.to_port)
    )
    bindings = input_bindings_for_node_view(projection, node_id)
    check_ports.update(port for port in bindings if _is_final_audit_check_port(port))
    selection = node_base_snapshot_selections_view(projection).get(node_id)
    if not check_ports:
        latest = latest_accepted_snapshot_id(projection)
        if latest is not None and (selection is None or selection.get("selection") is None):
            return latest, ""
        selected, reason = _configured_base_snapshot_id_for_node(projection, payload, node_id)
        if selected is None:
            return None, reason
        if latest is not None and selected != latest:
            return None, "final_audit_snapshot_selection_is_not_latest_accepted"
        return selected, ""

    check_ids: dict[str, str] = {}
    for port in check_ports:
        binding = bindings.get(port)
        if binding is None or len(binding.record_ids) != 1:
            return None, "missing_or_inconsistent_final_audit_snapshot_evidence"
        record_id = binding.record_ids[0]
        if not isinstance(output_record_payload_view(projection, record_id), CheckResultRecord):
            return None, "missing_or_inconsistent_final_audit_snapshot_evidence"
        check_ids[port] = record_id

    # The explicitly named final acceptance is authoritative; other check
    # inputs can be historical context. Without it, no generic check port is
    # privileged over another, and every bound check must identify one tree.
    authority_ports = (
        {"dynamic_feature_acceptance"}
        if "dynamic_feature_acceptance" in check_ports
        else check_ports
    )
    snapshots = {
        _final_audit_check_snapshot_id(projection, check_ids[port]) for port in authority_ports
    }
    if None in snapshots or len(snapshots) != 1:
        return None, "missing_or_inconsistent_final_audit_snapshot_evidence"
    snapshot_id = next(iter(snapshots))
    assert snapshot_id is not None
    if selection is None or selection.get("selection") is None:
        selected = snapshot_id
    else:
        selected, reason = _configured_base_snapshot_id_for_node(projection, payload, node_id)
        if selected is None:
            return None, reason
        if selected != snapshot_id:
            return None, "final_audit_snapshot_selection_conflicts_with_check"
    latest = latest_accepted_snapshot_id(projection)
    if latest is None:
        return None, "missing_latest_accepted_snapshot"
    if selected != latest:
        return None, "final_audit_check_is_not_latest_accepted_snapshot"
    return selected, ""


def _is_final_audit_check_port(port: object) -> bool:
    return isinstance(port, str) and (
        port in {"dynamic_feature_acceptance", "check_result"} or port.startswith("check_result_")
    )


def _final_audit_admission_error(projection: GraphProjection, node_id: str) -> str | None:
    """Require named acceptance evidence and resolve typed audits before leasing."""
    node = node_payload_view(projection, node_id) or {}
    if node.get("kind") != "verifier" or node.get("semantic_stage") != "final_audit":
        return None
    bindings = input_bindings_for_node_view(projection, node_id)
    check_binding = bindings.get("dynamic_feature_acceptance")
    if check_binding is None or len(check_binding.record_ids) != 1:
        return "final_audit_requires_canonical_acceptance_check"
    edge = edges_view(projection).get(check_binding.edge_id or "")
    if (
        edge is None
        or not edge.required
        or edge.to_node_id != node_id
        or edge.to_port != "dynamic_feature_acceptance"
        or edge.from_port != "check_result"
    ):
        return "final_audit_requires_required_acceptance_check"
    raw_inputs = node.get("inputs")
    declarations: list[dict[str, Any]] = []
    if isinstance(raw_inputs, list):
        for raw_input in cast(list[Any], raw_inputs):
            if isinstance(raw_input, dict):
                declaration = cast(dict[str, Any], raw_input)
                if declaration.get("port") == "dynamic_feature_acceptance":
                    declarations.append(declaration)
    if any(item.get("required") is False for item in declarations):
        return "final_audit_requires_required_acceptance_check"
    try:
        applicability = resolve_decision_applicability(projection, node_id)
        if applicability is not None:
            if not any(
                item.get("direction") == "input"
                and item.get("schema") == "CheckResult"
                and item.get("required") is not False
                for item in declarations
            ):
                return "final_audit_requires_required_acceptance_check"
            context = resolve_verification_decision_context(projection, node_id)
            authority = final_audit_check_authority(projection, check_binding.record_ids[0])
            if authority is None or context.candidate_record_ids != (authority[1],):
                return "final_audit_candidate_conflicts_with_acceptance_check"
    except (DecisionContractResolutionError, EvidenceClosureError, ValidationError):
        return "invalid_final_audit_decision_evidence"
    return None


def _final_audit_check_snapshot_id(projection: GraphProjection, record_id: str) -> str | None:
    authority = final_audit_check_authority(projection, record_id)
    return authority[0] if authority is not None else None


def final_audit_check_authority(
    projection: GraphProjection, record_id: str
) -> tuple[str, str] | None:
    """Return the checked snapshot and exact candidate for current passing evidence."""
    check = output_record_payload_view(projection, record_id)
    if (
        not isinstance(check, CheckResultRecord)
        or check.value.status != "passed"
        or check.value.classification != "passed"
    ):
        return None
    latest = check_results_view(projection).get(check.producer_node_id)
    if latest is None or latest.record_id != record_id:
        return None
    candidate_record_id = final_audit_check_candidate_id(
        check, lambda candidate_id: output_record_payload_view(projection, candidate_id)
    )
    if candidate_record_id is None:
        return None
    snapshot_id = check.value.execution_snapshot_id or check.value.base_snapshot_id
    if not snapshot_id:
        return None
    files = file_state_records_view(projection)
    authorities = task_region_snapshot_authority_view(projection)
    units = task_units_view(projection)
    matching: list[tuple[str, str]] = []
    for candidate_id in (candidate_record_id,):
        candidate = output_record_payload_view(projection, candidate_id)
        if not isinstance(candidate, CandidateRecord) or not candidate.task_region_id:
            continue
        region = authorities.get(candidate.task_region_id)
        accepted = region.accepted_snapshot if region is not None else None
        current = region.current_candidate_snapshot if region is not None else None
        if (
            accepted is None
            or current is None
            or task_states_view(projection).get(candidate.task_region_id) != "accepted"
            or accepted.candidate_id != candidate.candidate_id
            or current.candidate_id != accepted.candidate_id
            or current.file_state_record_id != accepted.file_state_record_id
            or current.snapshot_id != accepted.snapshot_id
            or check.candidate_id not in {candidate.record_id, candidate.candidate_id}
            or check.candidate_record_id not in {None, candidate.record_id}
        ):
            continue
        candidate_files = set(candidate.file_state_record_ids)
        if candidate.file_state_record_id is not None:
            candidate_files.add(candidate.file_state_record_id)
        for file_id in candidate_files.intersection(check.file_state_record_ids):
            file_state = files.get(file_id)
            if (
                file_state is None
                or file_state.verdict != "captured"
                or file_state.compromised
                or file_state.superseded_pending
                or file_state.producer_node_id != candidate.producer_node_id
                or file_state.snapshot_id != snapshot_id
                or accepted.snapshot_id != snapshot_id
                or accepted.file_state_record_id != file_id
                or not {candidate.record_id, file_id}.issubset(check.evaluated_record_ids)
            ):
                continue
            unit = units.get(candidate.task_region_id)
            if unit is not None and (
                unit.unit.status != "closed"
                or unit.unit.accepted_candidate_id != candidate.candidate_id
                or unit.latest_candidate_record_id != candidate.record_id
            ):
                continue
            matching.append((candidate.record_id, file_id))
    matches = set(matching)
    return (snapshot_id, next(iter(matches))[0]) if len(matches) == 1 else None


def _configured_base_snapshot_id_for_node(
    projection: GraphProjection,
    payload: ScheduleTickCommand,
    node_id: str,
) -> tuple[str | None, str]:
    """Resolve a node's semantic base snapshot to a real file-state snapshot ID."""
    selection_contract = node_base_snapshot_selections_view(projection).get(node_id)
    selection = selection_contract.get("selection") if selection_contract is not None else None
    if selection == "run_baseline":
        if payload.base_snapshot_id:
            return payload.base_snapshot_id, ""
        return _legacy_bound_snapshot_id(projection, node_id), "missing_run_baseline_snapshot"
    if selection == "latest_accepted":
        latest = latest_accepted_snapshot_id(projection)
        if latest is None:
            return None, "missing_latest_accepted_snapshot"
        return latest, ""
    if selection == "accepted_region":
        region_id = selection_contract.get("region_id") if selection_contract is not None else None
        region = task_region_snapshot_authority_view(projection).get(region_id or "")
        if region is None or region.accepted_snapshot is None:
            return None, f"missing_accepted_region_snapshot:{region_id or 'unspecified'}"
        return region.accepted_snapshot.snapshot_id, ""
    if selection == "rejected_candidate":
        candidate_id = (
            selection_contract.get("candidate_id") if selection_contract is not None else None
        )
        node = node_payload_view(projection, node_id) or {}
        if node.get("correction_trigger") in {"failed_final_audit", "failed_final_acceptance"}:
            # A run-wide obligation can reject an accepted candidate. Its
            # logical ID may also name an unrelated rejected candidate in a
            # legacy graph; only its authenticated evidence selects a tree.
            if isinstance(candidate_id, str):
                audited_snapshot = _run_wide_rejected_snapshot_id(projection, node_id, candidate_id)
                if audited_snapshot is not None:
                    return audited_snapshot, ""
        else:
            rejected = [
                snapshot
                for region in task_region_snapshot_authority_view(projection).values()
                for snapshot in region.rejected_snapshots
                if snapshot.candidate_id == candidate_id
            ]
            # Legacy graph patches can reuse logical candidate IDs. If more
            # than one rejected tree matches, guessing by iteration order can
            # resume correction from a different region's work.
            if len(rejected) == 1:
                return rejected[0].snapshot_id, ""
        return None, f"missing_rejected_candidate_snapshot:{candidate_id or 'unspecified'}"
    if selection == "candidate_under_test":
        candidate_record_id = _bound_candidate_under_test_record_id(projection, node_id)
        if candidate_record_id is None:
            return None, "missing_candidate_under_test_binding"
        states = _candidate_bound_file_states(projection, candidate_record_id)
        if not states or states[0].snapshot_id is None:
            return None, f"missing_candidate_snapshot:{candidate_record_id}"
        return states[0].snapshot_id, ""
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


def _run_wide_rejected_snapshot_id(
    projection: GraphProjection, node_id: str, candidate_id: str
) -> str | None:
    """Resolve an accepted tree only for an authenticated run-wide failure.

    A final obligation can reject a candidate without reversing its unit's
    earlier acceptance. Recover from the exact tree that obligation evaluated,
    rather than adding the run-wide result to the unit's rejected snapshots.
    """
    node = node_payload_view(projection, node_id) or {}
    trigger = node.get("correction_trigger")
    if trigger not in {"failed_final_audit", "failed_final_acceptance"}:
        return None
    report_id = node.get("failed_verification_record_id")
    if not isinstance(report_id, str):
        return None
    bindings = input_bindings_for_node_view(projection, node_id)
    report_binding = bindings.get("verification_report")
    report = output_record_payload_view(projection, report_id)
    if (
        report_binding is None
        or report_binding.record_ids != [report_id]
        or not isinstance(report, VerificationReportRecord)
        or report.candidate_id != candidate_id
    ):
        return None

    # Audit reports may cite multiple batches. Select one exact candidate
    # record by logical candidate ID; never guess among duplicate records.
    candidates = [
        record
        for record_id in set(report.candidate_record_ids)
        if isinstance(
            (record := output_record_payload_view(projection, record_id)), CandidateRecord
        )
        and candidate_id in {record.record_id, record.candidate_id}
    ]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    if candidate.task_region_id is None:
        return None
    region_id = correction_superseded_task_region_id(projection, node)
    if region_id is None:
        if not _generic_audit_correction_is_proven(projection, node, bindings, report, candidate):
            return None
        region_id = candidate.task_region_id
    if (
        candidate.task_region_id != region_id
        or (
            report.candidate_record_id is not None
            and report.candidate_record_id != candidate.record_id
        )
        or candidate.record_id not in report.evaluated_record_ids
    ):
        return None
    candidate_file_ids = set(candidate.file_state_record_ids)
    if candidate.file_state_record_id is not None:
        candidate_file_ids.add(candidate.file_state_record_id)
    cited_file_ids = candidate_file_ids.intersection(report.file_state_record_ids)
    if len(cited_file_ids) != 1:
        return None
    file_state_id = next(iter(cited_file_ids))
    if file_state_id not in report.evaluated_record_ids:
        return None
    file_state = file_state_records_view(projection).get(file_state_id)
    if (
        file_state is None
        or not file_state.snapshot_id
        or file_state.compromised
        or file_state.superseded_pending
        or file_state.verdict != "captured"
        or file_state.producer_node_id != candidate.producer_node_id
        or file_state.candidate_id not in {None, candidate.candidate_id}
        or file_state.task_region_id not in {None, region_id}
    ):
        return None
    unit = task_units_view(projection).get(region_id)
    authority = task_region_snapshot_authority_view(projection).get(region_id)
    accepted = authority.accepted_snapshot if authority is not None else None
    if (
        accepted is None
        or accepted.candidate_id != candidate.candidate_id
        or accepted.file_state_record_id != file_state_id
        or accepted.snapshot_id != file_state.snapshot_id
    ):
        return None
    if unit is not None:
        if (
            unit.unit.status != "closed"
            or unit.unit.accepted_candidate_id != candidate.candidate_id
            or unit.latest_candidate_record_id != candidate.record_id
        ):
            return None
    else:
        # Legacy regions have no unit member index. Require the selected tree
        # to be both current and accepted, and its candidate identity to be
        # unambiguous even when logical candidate IDs have been reused.
        current = authority.current_candidate_snapshot if authority is not None else None
        matching_records = [
            record.record_id
            for record in output_record_payloads_by_type_view(
                projection, (CandidateRecord,)
            ).values()
            if isinstance(record, CandidateRecord)
            and record.candidate_id == candidate.candidate_id
            and record.task_region_id == region_id
            and file_state_id in {*record.file_state_record_ids, record.file_state_record_id}
        ]
        if (
            task_states_view(projection).get(region_id) != "accepted"
            or accepted.verification_outcome != "passed"
            or current is None
            or current.candidate_id != candidate.candidate_id
            or current.file_state_record_id != file_state_id
            or current.snapshot_id != file_state.snapshot_id
            or matching_records != [candidate.record_id]
        ):
            return None

    if trigger == "failed_final_acceptance":
        passed = passed_verification_results_by_record_id_view(projection).get(report_id)
        report_producer = node_payload_view(projection, report.producer_node_id) or {}
        report_in_region = (
            report.producer_node_id in unit.unit.evaluator_node_ids
            if unit is not None
            else report_producer.get("task_region_id") == region_id
        )
        if (
            not report_in_region
            or passed is None
            or passed.node_id != report.producer_node_id
            or passed.candidate_id != candidate_id
            or not _has_bound_final_acceptance_failure(
                projection, node, bindings, report, candidate, file_state_id
            )
        ):
            return None
    return file_state.snapshot_id


def _generic_audit_correction_is_proven(
    projection: GraphProjection,
    node: Mapping[str, Any],
    bindings: Mapping[str, Any],
    report: VerificationReportRecord,
    candidate: CandidateRecord,
) -> bool:
    """Authenticate an unstamped generic audit correction by its evidence.

    Reliable-plan producers use controller-stamped lineage instead. Partial or
    foreign stamps cannot fall through to this evidence path. The caller also
    requires the candidate's exact current accepted snapshot and, for a task
    unit, its closed state and exact accepted candidate record.
    """
    producer = node_payload_view(projection, candidate.producer_node_id) or {}
    audit = node_payload_view(projection, report.producer_node_id) or {}
    failed = failed_verification_results_by_record_id_view(projection).get(report.record_id)
    if (
        node.get("kind") != "worker"
        or node.get("semantic_stage") != "corrective_work"
        or node.get("correction_trigger") != "failed_final_audit"
        or node.get("failed_candidate_id") != report.candidate_id
        or node.get("base_snapshot_candidate_id") != report.candidate_id
        or any(
            node.get(field) is not None
            for field in ("recovery_reason", "recovery_of_node_id", "recovery_of_record_id")
        )
        or producer.get("kind") != "worker"
        or producer.get("semantic_stage") is not None
        or producer.get("task_region_id") != candidate.task_region_id
        or audit.get("kind") != "verifier"
        or audit.get("semantic_stage") != "final_audit"
        or report.outcome != "failed"
        or failed is None
        or failed.node_id != report.producer_node_id
        or failed.candidate_id != report.candidate_id
    ):
        return False

    raw_checks: object = node.get("evidence_check_record_ids")
    if not isinstance(raw_checks, list):
        return False
    raw_check_items = cast(list[object], raw_checks)
    checks = [item for item in raw_check_items if isinstance(item, str)]
    check_binding = bindings.get("check_result")
    gap_binding = bindings.get("classified_gap")
    gap_id = node.get("classified_gap_record_id")
    if (
        not checks
        or len(checks) != len(raw_check_items)
        or len(set(checks)) != len(checks)
        or check_binding is None
        or set(check_binding.record_ids) != set(checks)
        or not isinstance(gap_id, str)
        or gap_binding is None
        or gap_binding.record_ids != [gap_id]
    ):
        return False
    gap = output_record_payload_view(projection, gap_id)
    if (
        not isinstance(gap, GapClassificationRecord)
        or gap.value.classification != "corrective_work_required"
        or gap.value.task_region_id != candidate.task_region_id
    ):
        return False
    provenance = gap.provenance or {}
    cited = provenance.get("evaluated_record_ids", ())
    if not isinstance(cited, (list, tuple)):
        return False
    cited_ids = {item for item in cast(Sequence[object], cited) if isinstance(item, str)}
    if not {report.record_id, *checks}.issubset(cited_ids):
        return False
    candidate_files = set(candidate.file_state_record_ids)
    if candidate.file_state_record_id is not None:
        candidate_files.add(candidate.file_state_record_id)
    evaluated_files = candidate_files.intersection(report.file_state_record_ids)
    if len(evaluated_files) != 1:
        return False
    file_state_id = next(iter(evaluated_files))
    for check_id in checks:
        check = output_record_payload_view(projection, check_id)
        if (
            not isinstance(check, CheckResultRecord)
            or check.value.status != "passed"
            or check.value.classification != "passed"
            or check.candidate_id != report.candidate_id
            or check_id not in report.evaluated_record_ids
            or candidate.record_id not in check.candidate_record_ids
            or file_state_id not in check.file_state_record_ids
            or not {candidate.record_id, file_state_id}.issubset(check.evaluated_record_ids)
        ):
            return False
    return True


def _has_bound_final_acceptance_failure(
    projection: GraphProjection,
    node: Mapping[str, Any],
    bindings: Mapping[str, Any],
    report: VerificationReportRecord,
    candidate: CandidateRecord,
    file_state_id: str,
) -> bool:
    """Authenticate the failed final check separately from its passing report."""
    raw_check_ids: object = node.get(
        "evidence_check_record_ids", node.get("failed_check_record_ids")
    )
    if not isinstance(raw_check_ids, list):
        return False
    raw_items = cast(list[object], raw_check_ids)
    check_ids = [item for item in raw_items if isinstance(item, str)]
    check_binding = bindings.get("check_result")
    if (
        not check_ids
        or len(check_ids) != len(raw_items)
        or len(set(check_ids)) != len(check_ids)
        or check_binding is None
        or set(check_binding.record_ids) != set(check_ids)
    ):
        return False
    final_checks: list[CheckResultRecord] = []
    for check_id in check_ids:
        check = output_record_payload_view(projection, check_id)
        if not isinstance(check, CheckResultRecord) or check.value.status != "failed":
            return False
        producer = node_payload_view(projection, check.producer_node_id) or {}
        if producer.get("kind") == "check" and producer.get("semantic_stage") == "final_acceptance":
            final_checks.append(check)
    if len(final_checks) != 1:
        return False
    check = final_checks[0]
    check_bindings = input_bindings_for_node_view(projection, check.producer_node_id)
    return (
        check.candidate_id in {candidate.candidate_id, candidate.record_id}
        and (check.candidate_record_id is None or check.candidate_record_id == candidate.record_id)
        and candidate.record_id in check.candidate_record_ids
        and file_state_id in check.file_state_record_ids
        and {report.record_id, candidate.record_id, file_state_id}.issubset(
            check.evaluated_record_ids
        )
        and any(report.record_id in binding.record_ids for binding in check_bindings.values())
    )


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


def _bound_candidate_under_test_record_id(projection: GraphProjection, node_id: str) -> str | None:
    binding = input_bindings_for_node_view(projection, node_id).get("candidate_under_test")
    if binding is None or len(binding.record_ids) != 1:
        return None
    return binding.record_ids[0]


def _candidate_bound_file_states(
    projection: GraphProjection, candidate_record_id: str
) -> tuple[FileStateRecord, ...]:
    """Resolve safe file states that agree on the bound candidate's snapshot."""
    candidate = output_record_payload_view(projection, candidate_record_id)
    if not isinstance(candidate, CandidateRecord):
        return ()
    file_state_ids = {
        *candidate.file_state_record_ids,
        *candidate.value.file_state_record_ids,
    }
    if candidate.file_state_record_id is not None:
        file_state_ids.add(candidate.file_state_record_id)
    if candidate.value.file_state_record_id is not None:
        file_state_ids.add(candidate.value.file_state_record_id)
    if not file_state_ids:
        return ()
    records = file_state_records_view(projection)
    states: list[FileStateRecord] = []
    for record_id in sorted(file_state_ids):
        state = records.get(record_id)
        if (
            state is None
            or not state.snapshot_id
            or state.compromised
            or state.superseded_pending
            or state.verdict != "captured"
            or state.producer_node_id not in {None, candidate.producer_node_id}
            or state.candidate_id not in {None, candidate.candidate_id, candidate.record_id}
            or (
                candidate.task_region_id is not None
                and state.task_region_id not in {None, candidate.task_region_id}
            )
        ):
            return ()
        states.append(state)
    if len({state.snapshot_id for state in states}) != 1:
        return ()
    # Historical receipts can carry only part of the Git authority. Missing
    # fields add no conflicting evidence; each field that is present must
    # agree across every receipt for this snapshot.
    git_refs = [state.git for state in states if state.git is not None]
    if any(
        len(values) > 1
        for values in (
            {git_ref.ref for git_ref in git_refs if git_ref.ref is not None},
            {git_ref.commit_sha for git_ref in git_refs if git_ref.commit_sha is not None},
            {git_ref.tree_sha for git_ref in git_refs if git_ref.tree_sha is not None},
        )
    ):
        return ()
    return tuple(states)


def _candidate_bound_check_snapshot_id(projection: GraphProjection, node_id: str) -> str | None:
    """Return an accepted exact snapshot only when check execution can bind to it."""
    selection = node_base_snapshot_selections_view(projection).get(node_id)
    if selection is None or selection.get("selection") != "candidate_under_test":
        return None
    candidate_record_id = _bound_candidate_under_test_record_id(projection, node_id)
    if candidate_record_id is None:
        return None
    states = _candidate_bound_file_states(projection, candidate_record_id)
    if not states:
        return None
    # Several receipts may cite the same tree, including older receipts with
    # no Git metadata. The common authority was checked above; use a fully
    # stamped receipt if one is available to isolate the check workspace.
    for state in states:
        if (
            state.snapshot_id is not None
            and state.git is not None
            and state.git.ref == f"refs/orchestrator/snapshots/{state.snapshot_id}"
            and state.git.commit_sha is not None
            and state.git.tree_sha is not None
        ):
            return state.snapshot_id
    return None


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
    clock: Clock,
) -> list[EventEnvelope]:
    del payload
    run_state = query_run_state(projection)
    if run_state in {"cancelled", "completed", "failed"}:
        return [command_rejected(make_event, "reconcile", f"terminal run: {run_state}")]
    return _repair_events(projection, make_event, now=clock.now())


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
                        now=source_events[-1].timestamp,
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
    *,
    now: datetime,
) -> list[EventEnvelope]:
    active_lease_node_ids = _active_lease_node_ids(projection)
    output: list[EventEnvelope] = []
    output.extend(
        _failed_check_recovery_events(projection, active_lease_node_ids, make_event, now=now)
    )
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
    incoming_edges: Sequence[EdgeProjection],
) -> NodeScheduleInfo:
    required_edges = _required_edges_for_node(incoming_edges)
    upstream_node_ids = {edge.from_node_id for edge in required_edges}
    states = node_states_view(projection)
    kinds = node_kinds_view(projection)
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
        if kinds.get(node_id) == "check"
        else None
    )
    return NodeScheduleInfo(
        node_id=node_id,
        kind=kinds.get(node_id, "worker"),
        state=states[node_id],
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
            upstream_node_id: states[upstream_node_id]
            for upstream_node_id in upstream_node_ids
            if upstream_node_id in states
        },
        upstream_kinds={
            upstream_node_id: kinds[upstream_node_id]
            for upstream_node_id in upstream_node_ids
            if upstream_node_id in kinds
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


def _unclosed_unit_dependency(
    projection: GraphProjection,
    node_id: str,
    units: Mapping[str, TaskUnitFacts],
    incoming_edges: Sequence[EdgeProjection],
) -> bool:
    from orchestrator.graph.commands.patches import edge_backfill_producer_node_ids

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
    if not incoming_edges:
        return False
    is_gap_planner = _is_gap_planner(projection, node_id)
    bindings = input_bindings_for_node_view(projection, node_id)
    for facts in units.values():
        members = set(facts.unit.member_node_ids)
        if facts.unit.status == "closed" or node_id in members:
            continue
        for edge in incoming_edges:
            if not edge.required:
                continue
            binding = bindings.get(edge.to_port)
            if (
                is_gap_planner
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
                if is_gap_planner:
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


def _required_edges_for_node(incoming_edges: Sequence[EdgeProjection]) -> list[InputEdgeInfo]:
    return [
        InputEdgeInfo(
            from_node_id=edge.from_node_id,
            from_port=edge.from_port,
            to_node_id=edge.to_node_id,
            to_port=edge.to_port,
            required=edge.required,
            dependency_type=edge.dependency_type,
        )
        for edge in incoming_edges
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


def _final_audit_is_currently_ineligible(
    projection: GraphProjection, node_id: str, now: datetime
) -> bool:
    """Check current scheduler facts without guessing that other work is absent."""
    node = node_payload_view(projection, node_id) or {}
    if node.get("kind") != "verifier" or node.get("semantic_stage") != "final_audit":
        return False
    if _final_audit_admission_error(projection, node_id) is not None:
        return True
    edges = [edge for edge in edges_view(projection).values() if edge.to_node_id == node_id]
    if _unclosed_unit_dependency(projection, node_id, task_units_view(projection), edges):
        return True
    if _retry_backoff_deferred_reason(projection, node_id, now) is not None:
        return True
    payload = ScheduleTickCommand()
    scheduled = _node_schedule_info(projection, payload, node_id, edges)
    owners = task_builder_workspace_owners_view(projection)
    if (
        owners
        and node_id not in owners
        and any(
            claim.scope == "repo" and claim.mode == "write" for claim in scheduled.resource_claims
        )
    ):
        return True
    ready, _ = evaluate_readiness(
        replace(scheduled, state="planned"), query_run_state(projection) or "draft", [], []
    )
    if not ready:
        return True
    cache_hash = _cache_authority_hash_for_node(projection, node_id)
    expected_hash = cache_authority_binding(projection).hash
    if (cache_authority_is_new_format(projection) and cache_hash is None) or (
        cache_hash is not None and cache_hash != expected_hash
    ):
        return True
    selection = node_base_snapshot_selections_view(projection).get(node_id)
    if selection is not None and selection.get("selection") == "run_baseline":
        # The caller's baseline is supplied with its next tick, not stored in
        # this projection. Keep a possibly runnable audit as a blocker.
        return False
    snapshot_id, _ = resolve_node_base_snapshot(projection, payload, node_id)
    return snapshot_id is None


def _failed_check_recovery_events(
    projection: GraphProjection,
    active_lease_node_ids: list[str],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    now: datetime,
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
        state in {"planned", "blocked", "ready"}
        and not _final_audit_is_currently_ineligible(projection, node_id, now)
        for node_id, state in node_states_view(projection).items()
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
        if _failed_check_has_verification_owner(projection, failed_check, now=now):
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
    if active_lease_node_ids or any(
        _final_audit_admission_error(projection, node_id) is None
        for node_id in ready_nodes_view(projection)
    ):
        return []
    has_open_tasks = any(state != "accepted" for state in task_states_view(projection).values())

    routine_snapshot = _latest_routine_snapshot_record(projection)
    if routine_snapshot is None:
        return []

    output: list[EventEnvelope] = []
    for verification in _current_failed_verification_results(projection):
        if record_ids is not None and verification["record_id"] not in record_ids:
            continue
        source = node_payload_view(projection, verification["node_id"]) or {}
        is_final_audit = source.get("semantic_stage") == "final_audit"
        if (
            not has_open_tasks
            and not is_final_audit
            and not _retired_gap_accepts_failure(
                projection,
                verification["node_id"],
                "verification_report",
                verification["record_id"],
            )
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
        if node.get("semantic_stage") == "final_audit" and final_audit_failure_resolved(
            projection, verification_dict["record_id"]
        ):
            continue
        if (
            node.get("semantic_stage") != "final_audit"
            and verification_dict.get("candidate_id") in passed_candidates
        ):
            continue
        if node.get("semantic_stage") != "final_audit" and _superseded_by_later_regional_pass(
            projection, verification_dict
        ):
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
    *,
    now: datetime,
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
            or (
                node_states_view(projection).get(edge.to_node_id) in {"planned", "blocked", "ready"}
                and _final_audit_is_currently_ineligible(projection, edge.to_node_id, now)
            )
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
    "final_audit_check_authority",
    "handle_reconcile",
    "handle_seed_compiled_events",
    "handle_schedule_tick",
]
