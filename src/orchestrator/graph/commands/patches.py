"""Patch application and patch-event command handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, cast

from pydantic import ValidationError

from orchestrator.graph._error_rendering import safe_exception_reason, safe_validation_diagnostics
from orchestrator.graph.contracts import (
    DEFAULT_NODE_CONTRACTS,
    binding_policy,
    input_port_contract,
    validate_edge_payload,
)
from orchestrator.graph.macros import (
    MacroCheckBindingError,
    MacroInvocationValidationError,
    ReliablePlanMacroError,
    expand_patch_macros,
)
from orchestrator.graph.reliable_plan_evaluation import (
    ReliablePlanAssignmentCarrier,
    ReliablePlanAssignmentRole,
)
from orchestrator.graph.command_models import (
    CommandInvocation,
    PatchCommandContext,
    SubmitPatchCommand,
    submit_patch_operation_fingerprint,
    submit_patch_operation_key,
)
from orchestrator.graph.models import (
    ActorKind,
    AuthorityRequestRecord,
    DecisionRequestRecord,
    EventEnvelope,
    FailureRecord,
    GraphPatchAcceptedPayload,
    GraphPatchRejectedPayload,
    NodeCreatedPayload,
    PatchEnvelope,
    PatchOp,
    RecoveryPlanRecord,
    VerificationReportRecord,
    normalize_record_selector,
    record_selector_matches,
)
from orchestrator.graph.decisions import resolve_decision_applicability
from orchestrator.graph.semantic_applicability import correction_superseded_task_region_id
from orchestrator.graph.patch_validator import (
    iter_patch_node_payloads,
    normalize_patch_node_payload,
    normalize_patch_nodes,
    patch_node_default_kind,
    validate_patch,
)
from orchestrator.graph.patch_task_units import (
    PatchTaskUnitError,
    plan_patch_task_units,
    scope_run_obligations,
    suppress_unit_failure_binding,
    suppress_unaccepted_unit_binding,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    accepted_record_summaries_by_id_view,
    edges_view,
    last_deferred_reasons_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    node_states_view,
    output_record_payload_view,
    output_record_payloads_view,
    output_records_by_node_port_view,
    planner_generation_budget,
    planner_generations_view,
    planner_sessions_view,
    reliable_plan_successor_horizon_materialized,
    routine_snapshot_dynamic_feature_view,
    routine_snapshot_task_units_enabled,
    run_state as query_run_state,
)


def apply_patch_command(
    projection: GraphProjection,
    events: list[EventEnvelope],
    payload: SubmitPatchCommand,
    context: PatchCommandContext,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    actor_role = context.actor_role
    run_state = query_run_state(projection)
    paused_human_actor = (
        run_state == "paused"
        and context.actor is not None
        and context.actor.kind == ActorKind.HUMAN
        and actor_role == "human"
    )
    if run_state is not None and run_state != "active" and not paused_human_actor:
        return [
            _command_rejected(
                make_event,
                "submit_patch",
                f"run_not_active:{run_state or 'unknown'}",
            )
        ]
    if actor_role == "planner" and (
        context.actor is None or context.actor.kind != ActorKind.CONTROLLER
    ):
        try:
            applicability = resolve_decision_applicability(
                projection,
                context.proposed_by_node_id,
            )
        except ValueError:
            # Legacy generic planners have no decision-v1 applicability
            # contract. Keep their graph-patch path intact; managed ingress
            # still requires the active execution lease separately.
            applicability = None
        if applicability is not None and applicability.family in {
            "discovery_brief",
            "implementation_plan",
            "batch_decision",
            "correction_decision",
        }:
            return [
                _command_rejected(
                    make_event,
                    "submit_patch",
                    "decision_v1_successor_planner_cannot_submit_graph_patch",
                )
            ]
    try:
        ops = expand_patch_macros(
            payload.ops,
            payload.macro_invocations,
            context.proposed_by_node_id,
            projection=projection,
            patch_id=payload.patch_id,
        )
        ops = _stamp_reliable_plan_successor_authority(
            projection,
            context.proposed_by_node_id,
            ops,
        )
        if routine_snapshot_task_units_enabled(projection):
            ops = scope_run_obligations(ops)
        patch = PatchEnvelope.model_validate(
            {
                "patch_id": payload.patch_id,
                "proposed_by_node_id": context.proposed_by_node_id,
                "base_graph_position": payload.base_graph_position,
                # Validate the complete list at once.  Besides avoiding a
                # first-invalid-operation-only failure, this preserves Pydantic's
                # precise ``ops[index].field`` locations for tool feedback.
                "ops": ops,
                "rationale_record_id": payload.rationale_record_id,
            }
        )
    except (TypeError, ValueError) as exc:
        rejected_payload: dict[str, Any] = {
            "command_type": "submit_patch",
            "reason": safe_exception_reason(
                exc,
                code="malformed_patch",
                message="malformed patch",
            ),
            "patch_id": payload.patch_id,
            "actor_role": actor_role,
            "proposed_by_node_id": context.proposed_by_node_id,
            "base_graph_position": payload.base_graph_position,
        }
        if isinstance(exc, MacroCheckBindingError):
            rejected_payload["reason"] = f"{exc.message} [{exc.code}]"
            rejected_payload["diagnostics"] = exc.diagnostics
        elif isinstance(exc, MacroInvocationValidationError):
            rejected_payload["reason"] = "invalid macro arguments [invalid_macro_arguments]"
            rejected_payload["diagnostics"] = exc.diagnostics
        elif isinstance(exc, ReliablePlanMacroError):
            rejected_payload["reason"] = f"{exc.message} [{exc.code}]"
            rejected_payload["diagnostics"] = exc.diagnostics
        if isinstance(exc, ValidationError):
            rejected_payload["diagnostics"] = safe_validation_diagnostics(exc)
        return [
            make_event(
                "command_rejected",
                rejected_payload,
            )
        ]

    try:
        patch = normalize_patch_nodes(patch, projection, events)
    except ValueError as exc:
        return [
            make_event(
                "graph_patch_rejected",
                _patch_rejected_payload(
                    patch,
                    actor_role,
                    reason=str(exc),
                    read_set_diff=None,
                ),
            )
        ]

    declarations = []
    if routine_snapshot_task_units_enabled(projection):
        try:
            patch, declarations = plan_patch_task_units(patch, projection)
        except PatchTaskUnitError as exc:
            return [
                make_event(
                    "graph_patch_rejected",
                    _patch_rejected_payload(patch, actor_role, reason=str(exc), read_set_diff=None),
                )
            ]

    if paused_human_actor:
        repair_rejection = _paused_human_repair_rejection(
            projection,
            patch,
            current_position=context.current_graph_position,
        )
        if repair_rejection is not None:
            return [
                make_event(
                    "graph_patch_rejected",
                    _patch_rejected_payload(
                        patch,
                        actor_role,
                        reason=repair_rejection,
                        read_set_diff=None,
                    ),
                )
            ]

    current_position = context.current_graph_position
    events_since_base = [event for event in events if event.position > patch.base_graph_position]
    result = validate_patch(patch, current_position, events_since_base, projection, actor_role)
    if not result.accepted:
        return [
            make_event(
                "graph_patch_rejected",
                _patch_rejected_payload(
                    patch,
                    actor_role,
                    reason=result.rejection_reason,
                    read_set_diff=result.read_set_diff,
                    diagnostics=result.diagnostics,
                ),
            )
        ]

    successor_planner_node_ids = _successor_planner_node_ids(patch)
    reliable_plan_rejection = _reliable_plan_successor_authority_rejection(
        projection,
        patch,
        successor_planner_node_ids,
    )
    if reliable_plan_rejection is not None:
        return [
            make_event(
                "graph_patch_rejected",
                _patch_rejected_payload(
                    patch,
                    actor_role,
                    reason=reliable_plan_rejection,
                    read_set_diff=None,
                ),
            )
        ]
    if actor_role == "planner" and len(successor_planner_node_ids) > 1:
        return [
            make_event(
                "graph_patch_rejected",
                _patch_rejected_payload(
                    patch,
                    actor_role,
                    reason="multiple_successor_planners_not_allowed",
                    read_set_diff=None,
                ),
            )
        ]
    if actor_role == "planner" and successor_planner_node_ids:
        budget_rejection = _planner_budget_rejection(projection, patch)
        if budget_rejection is not None:
            gate_node_id = payload.budget_gate_node_id or (
                f"gate-planner-budget-{patch.proposed_by_node_id}"
            )
            return [
                make_event(
                    "graph_patch_rejected",
                    {
                        **_patch_rejected_payload(
                            patch,
                            actor_role,
                            reason="planner_generation_budget_exhausted",
                            read_set_diff=None,
                        ),
                        "budget": budget_rejection["budget"],
                        "count": budget_rejection["count"],
                    },
                ),
                node_created_event(
                    projection,
                    make_event,
                    {
                        "node_id": gate_node_id,
                        "kind": "gate",
                        "state": "planned",
                        "role": "planner_generation_budget_gate",
                        "guarded_planner_node_id": patch.proposed_by_node_id,
                        "rejected_patch_id": patch.patch_id,
                        "reason": "planner_generation_budget_exhausted",
                    },
                ),
                make_event(
                    "node_state_changed",
                    {
                        "node_id": gate_node_id,
                        "new_state": "ready",
                        "trigger": "planner_generation_budget_exhausted",
                    },
                ),
            ]

    request_record_error = _request_record_validation_error(patch)
    if request_record_error is not None:
        return [
            make_event(
                "graph_patch_rejected",
                _patch_rejected_payload(
                    patch,
                    actor_role,
                    reason=request_record_error,
                    read_set_diff=None,
                ),
            )
        ]

    parent_session_id = planner_sessions_view(projection).get(patch.proposed_by_node_id)
    carryover_record_id = payload.carryover_record_id
    carryover_edge_payload: dict[str, Any] | None = None
    if carryover_record_id is not None:
        carryover_error: str | None = None
        if carryover_record_id not in accepted_record_summaries_by_id_view(projection):
            carryover_error = f"unknown_carryover_record_id:{carryover_record_id}"
        elif successor_planner_node_ids:
            carryover_edge_payload, carryover_error = _carryover_binding_edge_payload(
                projection,
                carryover_record_id,
                successor_planner_node_ids[0],
            )
        if carryover_error is not None:
            return [
                make_event(
                    "graph_patch_rejected",
                    _patch_rejected_payload(
                        patch,
                        actor_role,
                        reason=carryover_error,
                        read_set_diff=None,
                    ),
                )
            ]
    output = [
        make_event(
            "graph_patch_accepted",
            GraphPatchAcceptedPayload.model_validate(
                {
                    "patch_id": patch.patch_id,
                    "base_graph_position": patch.base_graph_position,
                    "actor_role": actor_role,
                    "proposed_by_node_id": patch.proposed_by_node_id,
                    "successor_planner_node_ids": successor_planner_node_ids,
                    "session_id": parent_session_id,
                    "carryover_record_id": carryover_record_id,
                    "operation_key": submit_patch_operation_key(payload),
                    "operation_fingerprint": submit_patch_operation_fingerprint(payload),
                }
            ).model_dump(mode="json"),
        )
    ]
    for op in patch.ops:
        output.extend(
            _patch_op_events(
                op,
                projection,
                events,
                make_event,
                patch_id=patch.patch_id,
                inherited_session_id=parent_session_id,
                carryover_record_id=carryover_record_id,
            )
        )
    output.extend(
        make_event("task_unit_declared", declaration.model_dump(mode="json"))
        for declaration in declarations
    )
    if carryover_record_id is not None and successor_planner_node_ids:
        assert carryover_edge_payload is not None
        carryover_edge_payload["patch_id"] = patch.patch_id
        output.append(make_event("edge_created", carryover_edge_payload))
        output.append(
            make_event(
                "input_bound",
                {
                    "edge_id": carryover_edge_payload["edge_id"],
                    "to_node_id": successor_planner_node_ids[0],
                    "to_port": "session_carryover",
                    "record_ids": [carryover_record_id],
                    "bound_at_position": 0,
                    "binding_policy": carryover_edge_payload["binding_policy"],
                },
            )
        )
    from orchestrator.graph.commands.schedule import source_repair_events

    output.extend(source_repair_events(projection, events, output, make_event))
    return output


def _paused_human_repair_rejection(
    projection: GraphProjection,
    patch: PatchEnvelope,
    *,
    current_position: int,
) -> str | None:
    """Restrict the paused exception to an exact executable-node replacement."""
    if patch.base_graph_position != current_position:
        return "paused human repair requires the current graph position"
    ops = [op.model_dump(mode="json", exclude_none=True) for op in patch.ops]
    if any(op.get("op") not in {"retire_node", "create_node", "create_edge"} for op in ops):
        return "paused human repair permits only retire_node, create_node, and create_edge"
    retire_ops = [op for op in ops if op.get("op") == "retire_node"]
    if len(retire_ops) != 1:
        return "paused human repair requires exactly one executable node retirement"
    retired_id = retire_ops[0].get("node_id")
    if not isinstance(retired_id, str):
        return "paused human repair may retire only an eligible executable node"
    retired = node_payload_view(projection, retired_id)
    if retired is None:
        return "paused human repair target is not readable"
    retired = normalize_patch_node_payload(
        projection,
        {"node": retired},
        node_key="node",
        default_kind=str(retired.get("kind", "worker")),
    )
    retired_state = node_states_view(projection).get(retired_id)
    legacy_contract_repair = retired_state == "blocked" and (
        _blocked_legacy_invalid_contract_repair_allowed(projection, retired_id, retired)
    )
    if retired_state != "failed" and not legacy_contract_repair:
        return "paused human repair may retire only an eligible executable node"

    created_nodes = [
        cast(dict[str, Any], op["node"])
        for op in ops
        if op.get("op") == "create_node" and isinstance(op.get("node"), dict)
    ]
    if len(created_nodes) != 1:
        return "paused human repair requires exactly one executable replacement node"
    executable_replacements = [
        node
        for node in created_nodes
        if node.get("kind") in {"worker", "verifier", "check", "planner"}
    ]
    if len(executable_replacements) != 1:
        return "paused human repair requires exactly one executable replacement node"
    replacement = executable_replacements[0]
    replacement_id = replacement.get("node_id")
    if not isinstance(replacement_id, str) or replacement_id == retired_id:
        return "paused human repair replacement must have a distinct node id"
    if replacement.get("state") != "planned":
        return "paused human repair replacement must be planned"
    if legacy_contract_repair:
        expected_effect_contract = (
            "effectful_write" if retired.get("access_mode") == "write" else "read_only_semantic"
        )
        if replacement.get("effect_contract") != expected_effect_contract:
            return "paused human legacy repair may add only the access-derived effect_contract"
    elif retired.get("effect_contract") != replacement.get("effect_contract"):
        return "paused human repair replacement must preserve effect_contract"
    try:
        retired_contract = _closed_paused_repair_node_payload(
            retired,
            strict_authority_mirrors=False,
        )
        replacement_contract = _closed_paused_repair_node_payload(
            replacement,
            strict_authority_mirrors=True,
        )
    except ValueError as exc:
        return f"paused human repair node contract is not closed: {exc}"
    retired_contract["node_id"] = replacement_id
    retired_contract["state"] = "planned"
    retired_contract["patch_id"] = replacement_contract["patch_id"]
    if legacy_contract_repair:
        retired_contract["effect_contract"] = replacement_contract["effect_contract"]
        retired_outputs = retired_contract.get("outputs")
        replacement_outputs = replacement_contract.get("outputs")
        if not retired_outputs and replacement_outputs:
            typed_replacement_outputs = cast(list[dict[str, Any]], replacement_outputs)
            required_outgoing_ports = {
                edge.from_port
                for edge in edges_view(projection).values()
                if edge.required and edge.from_node_id == retired_id
            }
            replacement_output_ports = {
                str(output.get("port")) for output in typed_replacement_outputs
            }
            if replacement_output_ports != required_outgoing_ports:
                return (
                    "paused human legacy repair may declare only outputs required by "
                    "preserved outgoing edges"
                )
            retired_contract["outputs"] = replacement_outputs
    if retired_contract != replacement_contract:
        differing_fields = sorted(
            field
            for field in retired_contract.keys() | replacement_contract.keys()
            if retired_contract.get(field) != replacement_contract.get(field)
        )
        changed = differing_fields[0] if differing_fields else "unknown field"
        return f"paused human repair replacement must preserve {changed}"

    patch_edges = [op for op in ops if op.get("op") == "create_edge"]
    required_adjacent_edges = [
        edge
        for edge in edges_view(projection).values()
        if edge.required and (edge.to_node_id == retired_id or edge.from_node_id == retired_id)
    ]
    matched_patch_edge_ids: set[str] = set()
    for edge in required_adjacent_edges:
        if edge.to_node_id == retired_id:
            matched_candidates = [
                candidate
                for candidate in patch_edges
                if _paused_repair_edge_matches(
                    edge.model_dump(mode="json", exclude_none=True),
                    candidate,
                    retired_id=retired_id,
                    replacement_id=replacement_id,
                    direction="incoming",
                )
            ]
            if len(matched_candidates) != 1:
                return f"paused human repair must preserve required incoming edge {edge.edge_id}"
        else:
            matched_candidates = [
                candidate
                for candidate in patch_edges
                if _paused_repair_edge_matches(
                    edge.model_dump(mode="json", exclude_none=True),
                    candidate,
                    retired_id=retired_id,
                    replacement_id=replacement_id,
                    direction="outgoing",
                )
            ]
            if len(matched_candidates) != 1:
                return f"paused human repair must preserve required outgoing edge {edge.edge_id}"
        matched_edge_id = matched_candidates[0].get("edge_id")
        if not isinstance(matched_edge_id, str) or matched_edge_id in matched_patch_edge_ids:
            return "paused human repair must recreate each required edge exactly once"
        matched_patch_edge_ids.add(matched_edge_id)
    if len(patch_edges) != len(required_adjacent_edges):
        return "paused human repair must recreate exactly the required adjacent topology"
    return None


def _closed_paused_repair_node_payload(
    node: dict[str, Any],
    *,
    strict_authority_mirrors: bool,
) -> dict[str, Any]:
    """Return the complete closed NodeCreated contract with explicit defaults."""
    known_fields = set(NodeCreatedPayload.model_fields)
    known_fields.update(
        field.alias
        for field in NodeCreatedPayload.model_fields.values()
        if isinstance(field.alias, str)
    )
    unknown_fields = sorted(set(node) - known_fields)
    if unknown_fields:
        raise ValueError(f"unknown fields: {', '.join(unknown_fields)}")
    typed = NodeCreatedPayload.model_validate(node)
    normalized = typed.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=False,
        exclude_unset=False,
    )
    if typed.authority is not None:
        authority_fields = {
            "allowed_actions": typed.authority.allowed_actions,
            "resource_claims": [
                claim.model_dump(mode="json", exclude_none=False, exclude_unset=False)
                for claim in typed.authority.resource_claims
            ],
            "preconditions": typed.authority.preconditions,
        }
        for field, authority_value in authority_fields.items():
            normalized_value = normalized[field]
            if field == "resource_claims":
                normalized_value = [
                    claim.model_dump(mode="json", exclude_none=False, exclude_unset=False)
                    for claim in typed.resource_claims
                ]
            if strict_authority_mirrors and field in node and normalized_value != authority_value:
                raise ValueError(f"{field} conflicts with authority")
            normalized[field] = authority_value
    return normalized


def _blocked_legacy_invalid_contract_repair_allowed(
    projection: GraphProjection,
    node_id: str,
    node: dict[str, Any],
) -> bool:
    """Recognize only the historical missing-effect contract death blocker."""
    if (
        node.get("kind") not in {"worker", "verifier", "check", "planner"}
        or node.get("effect_contract") is not None
        or node.get("access_mode") not in {"read_only", "write"}
    ):
        return False
    if any(
        lease.node_id == node_id and lease.state in {"active", "suspended"}
        for lease in leases_view(projection).values()
    ):
        return False
    deferred_reason = last_deferred_reasons_view(projection).get(node_id)
    if not isinstance(deferred_reason, str) or not deferred_reason.startswith(
        "recovery_authorization_required:"
    ):
        return False
    failure_record_id = deferred_reason.removeprefix("recovery_authorization_required:")
    failure = output_record_payload_view(projection, failure_record_id)
    if not (
        isinstance(failure, FailureRecord)
        and failure.producer_node_id == node_id
        and failure.value.failed_node_id == node_id
        and failure.value.failure_class == "infrastructure_failure"
        and failure.value.error_class == "runtime_death_recovery_required"
        and failure.value.retryable
        and isinstance(failure.value.reason, str)
        and "submission quality gate contract is invalid" in failure.value.reason
        and "effect_contract is missing" in failure.value.reason
    ):
        return False
    recovery_plans = [
        record
        for record in output_record_payloads_view(projection).values()
        if isinstance(record, RecoveryPlanRecord)
        and record.producer_node_id == node_id
        and record.value.action == "pause"
        and record.value.failure_class == "infrastructure_failure"
        and record.value.retry_basis == "no_differentiating_action"
        and record.value.reason == failure.value.reason
    ]
    return len(recovery_plans) == 1


def _paused_repair_edge_matches(
    existing: dict[str, Any],
    candidate: dict[str, Any],
    *,
    retired_id: str,
    replacement_id: str,
    direction: Literal["incoming", "outgoing"],
) -> bool:
    if direction == "incoming":
        if (
            existing.get("to_node_id") != retired_id
            or candidate.get("to_node_id") != replacement_id
            or candidate.get("from_node_id") != existing.get("from_node_id")
        ):
            return False
    elif (
        existing.get("from_node_id") != retired_id
        or candidate.get("from_node_id") != replacement_id
        or candidate.get("to_node_id") != existing.get("to_node_id")
    ):
        return False
    fields = (
        "from_port",
        "to_port",
        "accepted_record_selector",
        "binding_policy",
        "prompt_hydration_policy",
        "freshness_policy",
        "purpose",
        "description",
        "selection",
        "metadata",
    )
    if any(candidate.get(field) != existing.get(field) for field in fields):
        return False
    return (candidate.get("required") is not False) == bool(existing.get("required", True)) and (
        candidate.get("dependency_type") or "input_binding"
    ) == existing.get("dependency_type", "input_binding")


def _patch_rejected_payload(
    patch: PatchEnvelope,
    actor_role: str,
    *,
    reason: str | None,
    read_set_diff: dict[str, Any] | None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return GraphPatchRejectedPayload.model_validate(
        {
            "patch_id": patch.patch_id,
            "base_graph_position": patch.base_graph_position,
            "actor_role": actor_role,
            "proposed_by_node_id": patch.proposed_by_node_id,
            "reason": reason,
            "read_set_diff": read_set_diff,
            "diagnostics": diagnostics,
        }
    ).model_dump(mode="json")


def _request_record_validation_error(patch: PatchEnvelope) -> str | None:
    ops = [op.model_dump(mode="json", exclude_none=True) for op in patch.ops]
    for _op_name, _node_key, node in iter_patch_node_payloads(ops):
        try:
            _request_record_bindings_for_node(node)
        except ValueError as exc:
            return safe_exception_reason(
                exc,
                code="invalid_request_record",
                message="invalid request record for patch node",
            )
    return None


def _successor_planner_node_ids(patch: PatchEnvelope) -> list[str]:
    node_ids: list[str] = []
    ops = [op.model_dump(mode="json", exclude_none=True) for op in patch.ops]
    for _op_name, _node_key, node in iter_patch_node_payloads(ops):
        if node.get("kind") != "planner" or node.get("role") != "planner":
            continue
        node_id = node.get("node_id")
        if isinstance(node_id, str):
            node_ids.append(node_id)
    return node_ids


def _stamp_reliable_plan_successor_authority(
    projection: GraphProjection,
    proposed_by_node_id: str,
    ops: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Propagate bounded sequential authority to the next horizon planner."""
    parent = node_payload_view(projection, proposed_by_node_id) or {}
    skeleton_id = parent.get("reliable_plan_skeleton_id")
    raw_carrier = parent.get("reliable_plan_assignment_carrier")
    carrier = (
        ReliablePlanAssignmentCarrier.model_validate(raw_carrier)
        if isinstance(raw_carrier, dict)
        else None
    )
    if isinstance(skeleton_id, str) and carrier is None:
        raise ValueError(
            "reliable-plan execution node is missing sealed assignment carrier; "
            "recreate the run with a qualified assignment arm"
        )
    raw_remaining = parent.get("reliable_plan_remaining_horizons")
    remaining = (
        raw_remaining
        if isinstance(raw_remaining, int) and not isinstance(raw_remaining, bool)
        else (1 if parent.get("reliable_plan_one_horizon_authorized") is True else 0)
    )
    parent_is_successor = parent.get("semantic_stage") == "successor_planning"
    child_remaining = max(remaining - (1 if parent_is_successor else 0), 0)
    dynamic_feature = routine_snapshot_dynamic_feature_view(projection) or {}
    planner_execution_limit = dynamic_feature.get("max_planner_executions_per_node")
    stamped: list[dict[str, Any]] = []
    for op in ops:
        copied: dict[str, Any] = {}
        for key, value in op.items():
            copied[key] = dict(cast(Mapping[str, Any], value)) if isinstance(value, dict) else value
        stamped.append(copied)
    for op_name, node_key, node in iter_patch_node_payloads(stamped):
        default_kind = patch_node_default_kind(op_name, node_key)
        effective_kind = node.get("kind", default_kind)
        if effective_kind not in {"planner", "worker", "verifier"}:
            continue
        requested_remaining = node.get("reliable_plan_remaining_horizons")
        same_horizon_amendment = (
            parent.get("semantic_stage") in {"successor_planning", "gap_planning"}
            and effective_kind == "planner"
            and isinstance(node.get("accepted_plan_amendment_record_id"), str)
            and node.get("planning_horizon") == parent.get("planning_horizon")
        )
        effective_child_remaining = child_remaining
        deferred_plan_successor = (
            parent.get("semantic_stage") == "discovery"
            and effective_kind == "planner"
            and node.get("node_id") == parent.get("decision_successor_node_id")
            and node.get("planning_horizon") == 1
        )
        if same_horizon_amendment or deferred_plan_successor:
            patch_budget = dynamic_feature.get("patch_budget")
            horizon = parent.get("planning_horizon") if same_horizon_amendment else 1
            if (
                not isinstance(requested_remaining, int)
                or isinstance(requested_remaining, bool)
                or requested_remaining < 1
                or not isinstance(patch_budget, int)
                or isinstance(patch_budget, bool)
                or not isinstance(horizon, int)
                or isinstance(horizon, bool)
                or horizon - 1 + requested_remaining > patch_budget
            ):
                raise ValueError(
                    "reliable-plan successor exceeds frozen dynamic-feature patch budget"
                )
            effective_child_remaining = requested_remaining
        for field_name in (
            "reliable_plan_assignment_carrier",
            "reliable_plan_assignment_role",
            "reliable_plan_selected_runner_type",
            "reliable_plan_skeleton_id",
            "reliable_plan_one_horizon_authorized",
            "reliable_plan_remaining_horizons",
            "reliable_plan_qualification_evidence_hash",
            "reliable_plan_successor_model",
            "reliable_plan_successor_profile",
            "runner_model_override",
            "profile",
        ):
            node.pop(field_name, None)
        if isinstance(skeleton_id, str) and carrier is not None:
            if op_name == "create_revision_attempt" and node_key == "worker_node":
                node["semantic_stage"] = "corrective_work"
            assignment_role: ReliablePlanAssignmentRole = (
                "correction_worker"
                if op_name == "create_revision_attempt" and node_key == "worker_node"
                else _reliable_plan_assignment_role(
                    node,
                    default_kind=default_kind,
                )
            )
            assignment = carrier.assignment_for(assignment_role)
            node["reliable_plan_assignment_carrier"] = carrier.model_dump(mode="json")
            node["reliable_plan_assignment_role"] = assignment_role
            node["reliable_plan_selected_runner_type"] = carrier.selected_runner_type
            node["reliable_plan_skeleton_id"] = skeleton_id
            node["reliable_plan_qualification_evidence_hash"] = parent.get(
                "reliable_plan_qualification_evidence_hash"
            )
            node["runner_model_override"] = assignment.model
            node["profile"] = assignment.profile.value
            if effective_kind == "planner":
                node["reliable_plan_one_horizon_authorized"] = effective_child_remaining > 0
                node["reliable_plan_remaining_horizons"] = effective_child_remaining
                if planner_execution_limit is not None:
                    node["max_attempts"] = planner_execution_limit
    return _stamp_failed_verification_correction_lineage(projection, stamped)


def _stamp_failed_verification_correction_lineage(
    projection: GraphProjection,
    ops: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach controller-owned failed-verification lineage to proven corrections."""
    worker_proofs: dict[str, tuple[str, str, str, str]] = {}
    records = output_record_payloads_view(projection)
    for op in ops:
        raw_node = op.get("node")
        if op.get("op") != "create_node" or not isinstance(raw_node, dict):
            continue
        node = cast(dict[str, Any], raw_node)
        failed_region_id = correction_superseded_task_region_id(
            projection,
            node,
            require_stamped_lineage=False,
        )
        failed_record_id = node.get("failed_verification_record_id")
        if failed_region_id is None or not isinstance(failed_record_id, str):
            continue
        report = records.get(failed_record_id)
        if not isinstance(report, VerificationReportRecord):
            continue
        node_id = node.get("node_id")
        task_region_id = node.get("task_region_id")
        candidate_id = node.get("candidate_id")
        if not all(isinstance(value, str) for value in (node_id, task_region_id, candidate_id)):
            continue
        worker_proofs[cast(str, node_id)] = (
            report.producer_node_id,
            failed_record_id,
            cast(str, node.get("failed_candidate_id")),
            cast(str, node.get("declared_batch_id")),
        )

    verifier_proofs: dict[str, tuple[str, str, str, str]] = {}
    for op in ops:
        if op.get("op") != "create_edge":
            continue
        worker_id = op.get("from_node_id")
        verifier_id = op.get("to_node_id")
        proof = worker_proofs.get(worker_id) if isinstance(worker_id, str) else None
        if (
            proof is not None
            and isinstance(verifier_id, str)
            and op.get("from_port") == "candidate"
            and op.get("to_port") == "candidate_under_test"
        ):
            verifier_proofs[verifier_id] = proof

    output: list[dict[str, Any]] = []
    for op in ops:
        copied = dict(op)
        raw_node = copied.get("node")
        if copied.get("op") == "create_node" and isinstance(raw_node, dict):
            node = dict(cast(dict[str, Any], raw_node))
            node_id = node.get("node_id")
            proof = (worker_proofs.get(node_id) if isinstance(node_id, str) else None) or (
                verifier_proofs.get(node_id) if isinstance(node_id, str) else None
            )
            if proof is not None:
                failed_node_id, failed_record_id, failed_candidate_id, batch_id = proof
                if (
                    node.get("semantic_stage") == "corrective_work"
                    and node.get("failed_candidate_id") == failed_candidate_id
                    and node.get("declared_batch_id") == batch_id
                ):
                    node["recovery_reason"] = "failed_verification"
                    node["recovery_of_node_id"] = failed_node_id
                    node["recovery_of_record_id"] = failed_record_id
                    copied["node"] = node
        output.append(copied)
    return output


def _reliable_plan_assignment_role(
    node: dict[str, Any],
    *,
    default_kind: str | None = None,
) -> ReliablePlanAssignmentRole:
    kind = node.get("kind", default_kind)
    stage = node.get("semantic_stage")
    role = node.get("role")
    if kind == "verifier":
        return "verifier"
    if kind == "planner":
        if stage == "successor_planning" or role == "gap_planner":
            return "successor_planner"
        return "successor_planner"
    if kind == "worker":
        if stage == "discovery":
            return "discovery_worker"
        if stage == "corrective_work" or role in {"correction_worker", "corrective_worker"}:
            return "correction_worker"
        if stage == "effectful_batch" or node.get("access_mode") == "write":
            return "implementation_worker"
        raise ValueError(
            f"reliable-plan worker {node.get('node_id', '<unknown>')} has ambiguous assignment role"
        )
    raise ValueError("reliable-plan assignment requested for non-model-backed node")


def _reliable_plan_successor_authority_rejection(
    projection: GraphProjection,
    patch: PatchEnvelope,
    successor_node_ids: list[str],
) -> str | None:
    parent = node_payload_view(projection, patch.proposed_by_node_id) or {}
    if not isinstance(parent.get("reliable_plan_skeleton_id"), str):
        return None
    if (
        parent.get("semantic_stage") == "successor_planning"
        and reliable_plan_successor_horizon_materialized(projection, patch.proposed_by_node_id)
        and not successor_node_ids
        and not _patch_creates_reliable_plan_finalization(patch)
    ):
        return "reliable_plan_horizon_already_materialized"
    if not successor_node_ids:
        return None
    raw_remaining = parent.get("reliable_plan_remaining_horizons")
    remaining = (
        raw_remaining
        if isinstance(raw_remaining, int) and not isinstance(raw_remaining, bool)
        else (1 if parent.get("reliable_plan_one_horizon_authorized") is True else 0)
    )
    amendment_successor_ids = {
        op.node.get("node_id")
        for op in patch.ops
        if op.op == "create_node"
        and isinstance(op.node, dict)
        and isinstance(op.node.get("accepted_plan_amendment_record_id"), str)
        and op.node.get("semantic_stage") == "successor_planning"
    }
    all_successors_are_amendments = bool(successor_node_ids) and set(successor_node_ids) == (
        amendment_successor_ids
    )
    deferred_plan_successor = parent.get(
        "semantic_stage"
    ) == "discovery" and successor_node_ids == [parent.get("decision_successor_node_id")]
    if (
        remaining <= 1
        and parent.get("semantic_stage") == "successor_planning"
        and not all_successors_are_amendments
    ):
        return "reliable_plan_successor_planning_not_authorized"
    if remaining <= 0 and not all_successors_are_amendments and not deferred_plan_successor:
        return "reliable_plan_successor_planning_not_authorized"
    expected_horizon = (
        int(parent.get("planning_horizon", 0)) + 1
        if parent.get("semantic_stage") == "successor_planning"
        or (parent.get("role") == "gap_planner" and isinstance(parent.get("planning_horizon"), int))
        else 1
    )
    for op in patch.ops:
        if op.op != "create_node" or not isinstance(op.node, dict):
            continue
        if op.node.get("node_id") not in successor_node_ids:
            continue
        same_horizon_amendment = (
            parent.get("semantic_stage") in {"successor_planning", "gap_planning"}
            and isinstance(op.node.get("accepted_plan_amendment_record_id"), str)
            and op.node.get("planning_horizon") == parent.get("planning_horizon")
        )
        if not same_horizon_amendment and op.node.get("planning_horizon") != expected_horizon:
            return "reliable_plan_authority_requires_next_sequential_horizon"
    return None


def _patch_creates_reliable_plan_finalization(patch: PatchEnvelope) -> bool:
    created = [op.node for op in patch.ops if op.op == "create_node" and isinstance(op.node, dict)]
    return (
        any(
            node.get("kind") == "worker" and node.get("semantic_stage") == "effectful_batch"
            for node in created
        )
        and any(
            node.get("kind") == "check"
            and node.get("semantic_stage") == "final_acceptance"
            and node.get("command_binding") == "dynamic_feature_acceptance"
            for node in created
        )
        and any(node.get("kind") == "final_gate" for node in created)
        and any(
            node.get("kind") == "verifier" and node.get("semantic_stage") == "final_audit"
            for node in created
        )
    )


def _planner_budget_rejection(
    projection: GraphProjection,
    patch: PatchEnvelope,
) -> dict[str, int] | None:
    parent_generation = planner_generations_view(projection).get(patch.proposed_by_node_id, 0)
    attempted_generation = parent_generation + 1
    budget = planner_generation_budget(projection)
    if attempted_generation <= budget:
        return None
    return {"budget": budget, "count": attempted_generation}


def _request_record_events_for_node(
    node_payload: dict[str, Any],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    output: list[EventEnvelope] = []
    for record_payload, to_port in _request_record_bindings_for_node(node_payload):
        output.append(make_event("output_record_accepted", record_payload))
        record_id = record_payload["record_id"]
        node_id = record_payload["producer_node_id"]
        target_contract = DEFAULT_NODE_CONTRACTS.contract_for(
            str(node_payload["kind"]),
            node_payload.get("role") if isinstance(node_payload.get("role"), str) else None,
        )
        assert target_contract is not None
        port_contract = input_port_contract(target_contract, to_port)
        assert port_contract is not None
        edge_payload = {
            "edge_id": f"edge-{record_id}-to-{node_id}-{to_port}",
            "from_node_id": node_id,
            "from_port": record_payload["port"],
            "to_node_id": node_id,
            "to_port": to_port,
            "required": port_contract.required,
            "dependency_type": "input_binding",
            "accepted_record_selector": {
                "record_type": record_payload["record_type"],
                "schema": record_payload["schema"],
            },
            "binding_policy": binding_policy(None, port_contract),
        }
        output.append(make_event("edge_created", edge_payload))
        output.append(
            make_event(
                "input_bound",
                {
                    "edge_id": edge_payload["edge_id"],
                    "to_node_id": node_id,
                    "to_port": to_port,
                    "record_ids": [record_id],
                    "bound_at_position": 0,
                    "binding_policy": edge_payload["binding_policy"],
                },
            )
        )
    return output


def _carryover_binding_edge_payload(
    projection: GraphProjection,
    record_id: str,
    successor_node_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    summary = accepted_record_summaries_by_id_view(projection).get(record_id)
    if summary is None:
        return None, f"unknown_carryover_record_id:{record_id}"
    source_node_id = summary.get("producer_node_id")
    source_port = summary.get("producer_port")
    record_type = summary.get("record_type")
    schema = summary.get("schema")
    if (
        not isinstance(source_node_id, str)
        or not isinstance(source_port, str)
        or not isinstance(record_type, str)
        or not isinstance(schema, str)
    ):
        return None, f"invalid_carryover_record_id:{record_id}"
    source_kind = node_kinds_view(projection).get(source_node_id)
    source_role = node_roles_view(projection).get(source_node_id)
    target_contract = DEFAULT_NODE_CONTRACTS.contract_for("planner", "planner")
    if source_kind is None or target_contract is None:
        return None, f"invalid_carryover_record_id:{record_id}"
    target_port = input_port_contract(target_contract, "session_carryover")
    if target_port is None:
        return None, f"invalid_carryover_record_id:{record_id}"
    edge_payload = {
        "edge_id": f"edge-session-carryover-{successor_node_id}",
        "from_node_id": source_node_id,
        "from_port": source_port,
        "to_node_id": successor_node_id,
        "to_port": "session_carryover",
        "required": target_port.required,
        "dependency_type": "input_binding",
        "accepted_record_selector": {"record_type": record_type, "schema": schema},
        "binding_policy": binding_policy(None, target_port),
    }
    edge_error = validate_edge_payload(
        edge_payload,
        source_kind=source_kind,
        source_role=source_role,
        target_kind="planner",
        target_role="planner",
    )
    if edge_error is not None:
        return None, f"invalid_carryover_record_id:{record_id}:{edge_error}"
    return edge_payload, None


def _request_record_bindings_for_node(
    node_payload: dict[str, Any],
) -> list[tuple[dict[str, Any], str]]:
    kind = node_payload.get("kind")
    if kind == "human_gate":
        record = _decision_request_record_for_node(node_payload)
        return [(record.model_dump(mode="json"), "decision_request")]
    if kind == "authority_request":
        record = _authority_request_record_for_node(node_payload)
        return [(record.model_dump(mode="json"), "authority_request_record")]
    return []


def _decision_request_record_for_node(node_payload: dict[str, Any]) -> DecisionRequestRecord:
    node_id = _required_node_id_for_request_record(node_payload)
    raw_request = _request_payload_object(node_payload, "decision_request")
    value = dict(raw_request)
    value.setdefault(
        "decision_type", _request_payload_string(node_payload, "decision_type") or "approval"
    )
    value.setdefault("options", ["approve", "reject"])
    value.setdefault(
        "consequence_summary",
        _request_payload_string(node_payload, "reason")
        or "Manual decision required before graph can continue.",
    )
    return DecisionRequestRecord.model_validate(
        {
            "record_id": _request_payload_string(node_payload, "decision_request_record_id")
            or f"decision-request-{node_id}",
            "record_kind": "graph_record",
            "record_type": "decision_request",
            "producer_node_id": node_id,
            "port": "decision_request",
            "schema": "DecisionRequest",
            "value": value,
        }
    )


def _authority_request_record_for_node(node_payload: dict[str, Any]) -> AuthorityRequestRecord:
    node_id = _required_node_id_for_request_record(node_payload)
    raw_request = _request_payload_object(
        node_payload,
        "authority_request_record",
        alias="authority_request",
    )
    value = dict(raw_request)
    value.setdefault(
        "reason", _request_payload_string(node_payload, "reason") or "Authority required."
    )
    target_region_id = _request_payload_string(node_payload, "task_region_id")
    if target_region_id is not None:
        value.setdefault("target_region_id", target_region_id)
    return AuthorityRequestRecord.model_validate(
        {
            "record_id": _request_payload_string(node_payload, "authority_request_record_id")
            or f"authority-request-{node_id}",
            "record_kind": "graph_record",
            "record_type": "authority_request_record",
            "producer_node_id": node_id,
            "port": "authority_request_record",
            "schema": "AuthorityRequest",
            "value": value,
        }
    )


def _required_node_id_for_request_record(node_payload: dict[str, Any]) -> str:
    node_id = node_payload.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        msg = "request record node requires node_id"
        raise ValueError(msg)
    return node_id


def _request_payload_object(
    node_payload: dict[str, Any],
    key: str,
    *,
    alias: str | None = None,
) -> dict[str, Any]:
    raw_request = node_payload.get(key)
    if raw_request is None and alias is not None:
        raw_request = node_payload.get(alias)
        key = alias if raw_request is not None else key
    if raw_request is None:
        return {}
    if not isinstance(raw_request, dict):
        msg = f"{key} must be an object"
        raise ValueError(msg)
    request = dict(cast(dict[str, Any], raw_request))
    value = request.get("value")
    if isinstance(value, dict):
        return dict(cast(dict[str, Any], value))
    return request


def _request_payload_string(node_payload: dict[str, Any], key: str) -> str | None:
    value = node_payload.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _patch_op_events(
    op: PatchOp,
    projection: GraphProjection,
    events: list[EventEnvelope],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    patch_id: str,
    inherited_session_id: str | None = None,
    carryover_record_id: str | None = None,
) -> list[EventEnvelope]:
    op_payload = _op_payload(op)
    if op.op == "create_node" and isinstance(op.node, dict):
        node_payload = dict(op.node)
        node_payload["patch_id"] = patch_id
        if node_payload.get("kind") == "planner" and node_payload.get("role") == "planner":
            if inherited_session_id is not None:
                node_payload.setdefault("session_id", inherited_session_id)
            _ensure_optional_session_carryover_input(node_payload)
            if carryover_record_id is not None:
                node_payload["carryover_record_id"] = carryover_record_id
        output = [node_created_event(projection, make_event, node_payload)]
        output.extend(_request_record_events_for_node(node_payload, make_event))
        return output
    if op.op == "create_edge":
        edge_id = op_payload.get("edge_id")
        required = op_payload.get("required")
        edge_payload = {
            "patch_id": patch_id,
            "edge_id": edge_id,
            "from_node_id": op.from_node_id,
            "from_port": op.from_port,
            "to_node_id": op.to_node_id,
            "to_port": op.to_port,
            "required": required if isinstance(required, bool) else True,
            "dependency_type": op_payload.get("dependency_type", "input_binding"),
        }
        for key in (
            "from_node_kind",
            "from_node_role",
            "purpose",
            "description",
            "selection",
            "binding_policy",
            "freshness_policy",
            "prompt_hydration_policy",
            "metadata",
        ):
            if key in op_payload:
                edge_payload[key] = op_payload[key]
        selector = op_payload.get("accepted_record_selector")
        if isinstance(selector, dict):
            edge_payload["accepted_record_selector"] = normalize_record_selector(selector)
        output = [make_event("edge_created", edge_payload)]
        output.extend(input_bound_events_for_edge(projection, edge_payload, make_event))
        return output
    if op.op == "retire_node" and isinstance(op.node_id, str):
        return [
            make_event("node_retired", {"node_id": op.node_id}),
            make_event(
                "node_state_changed",
                {"node_id": op.node_id, "new_state": "retired", "trigger": "graph_patch_accepted"},
            ),
        ]
    if op.op == "create_gate":
        node_payload = dict(op.node or {})
        node_payload["patch_id"] = patch_id
        return [make_event("node_created", node_payload)]
    if op.op == "create_revision_attempt":
        worker_node = dict(op.worker_node or {})
        verifier_node = dict(op.verifier_node or {})
        task_region_id = str(op_payload.get("task_region_id", "revision"))
        worker_node["patch_id"] = patch_id
        verifier_node["patch_id"] = patch_id
        worker_event = node_created_event(projection, make_event, worker_node)
        verifier_event = node_created_event(projection, make_event, verifier_node)
        revision_node = {
            "node_id": f"revision-{task_region_id}",
            "kind": "task_projection",
            "state": "planned",
        }
        return [
            make_event(
                "revision_created",
                {
                    "node": revision_node,
                    "worker_node": worker_event.payload,
                    "verifier_node": verifier_event.payload,
                },
            ),
            worker_event,
            verifier_event,
        ]
    if op.op == "create_appeal":
        node_payload = dict(op.node or {})
        node_payload["patch_id"] = patch_id
        appeal_payload = {
            key: value for key, value in op_payload.items() if key not in {"op", "node"}
        }
        appeal_payload.setdefault("node_id", node_payload["node_id"])
        return [
            make_event("node_created", node_payload),
            make_event("appeal_opened", appeal_payload),
        ]
    if op.op == "set_resource_claims" and isinstance(op.node_id, str):
        return [
            make_event(
                "node_authority_changed",
                {
                    "node_id": op.node_id,
                    "resource_claims": [claim.model_dump() for claim in op.resource_claims or []],
                },
            )
        ]
    if op.op == "set_allowed_actions" and isinstance(op.node_id, str):
        return [
            make_event(
                "node_authority_changed",
                {
                    "node_id": op.node_id,
                    "allowed_actions": list(op.allowed_actions or []),
                },
            )
        ]
    if op.op == "mark_plan_region_suspect":
        return [
            make_event(
                "plan_region_marked_suspect",
                {key: value for key, value in op_payload.items() if key != "op"},
            )
        ]
    return []


def _ensure_optional_session_carryover_input(node_payload: dict[str, Any]) -> None:
    inputs = node_payload.get("inputs")
    if not isinstance(inputs, list):
        node_payload["inputs"] = [
            {"port": "session_carryover", "direction": "input", "required": False}
        ]
        return
    typed_inputs = cast(list[Any], inputs)
    for raw_input in typed_inputs:
        if not isinstance(raw_input, dict):
            continue
        input_payload = cast(dict[str, Any], raw_input)
        if input_payload.get("port") == "session_carryover":
            input_payload["required"] = False
            return
    typed_inputs.append({"port": "session_carryover", "direction": "input", "required": False})


def _command_rejected(
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    command_type: str,
    reason: str,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> EventEnvelope:
    payload: dict[str, Any] = {
        "command_type": command_type,
        "reason": reason,
    }
    if diagnostics is not None:
        payload["diagnostics"] = diagnostics
    return make_event(
        "command_rejected",
        payload,
    )


def _op_payload(op: PatchOp) -> dict[str, Any]:
    return op.model_dump(exclude_none=True)


def node_created_event(
    projection: GraphProjection,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    payload: dict[str, Any],
) -> EventEnvelope:
    """Single authority-normalizing constructor for command-created nodes."""
    raw_kind = payload.get("kind")
    default_kind = raw_kind if isinstance(raw_kind, str) else "worker"
    normalized = normalize_patch_node_payload(
        projection,
        {"node": payload},
        node_key="node",
        default_kind=default_kind,
    )
    return make_event("node_created", normalized)


def input_bound_events_for_edge(
    projection: GraphProjection,
    edge_payload: dict[str, Any],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    producer_filter: set[str] | None = None,
) -> list[EventEnvelope]:
    if edge_payload.get("dependency_type", "input_binding") != "input_binding":
        return []
    edge_id = edge_payload.get("edge_id")
    from_node_id = edge_payload.get("from_node_id")
    from_port = edge_payload.get("from_port")
    to_node_id = edge_payload.get("to_node_id")
    to_port = edge_payload.get("to_port")
    if not all(
        isinstance(value, str) for value in (edge_id, from_node_id, from_port, to_node_id, to_port)
    ):
        return []
    typed_edge_id = cast(str, edge_id)
    typed_from_node_id = cast(str, from_node_id)
    typed_from_port = cast(str, from_port)
    typed_to_node_id = cast(str, to_node_id)
    typed_to_port = cast(str, to_port)

    output: list[EventEnvelope] = []
    for producer_node_id in edge_backfill_producer_node_ids(
        projection,
        edge_payload,
        typed_from_node_id,
    ):
        if producer_filter is not None and producer_node_id not in producer_filter:
            continue
        records_by_port = output_records_by_node_port_view(projection).get(producer_node_id, {})
        for record in records_by_port.get(typed_from_port, []):
            record_payload = record.model_dump(mode="json")
            record_id = record_payload.get("record_id")
            if not isinstance(record_id, str):
                continue
            if not record_selector_matches(
                edge_payload.get("accepted_record_selector"),
                record_payload,
            ):
                continue
            if suppress_unit_failure_binding(
                projection, producer_node_id, typed_to_node_id, record_payload
            ):
                continue
            if suppress_unaccepted_unit_binding(
                projection, producer_node_id, typed_to_node_id, record_payload
            ):
                continue
            binding_payload: dict[str, Any] = {
                "edge_id": typed_edge_id,
                "to_node_id": typed_to_node_id,
                "to_port": typed_to_port,
                "record_ids": [record_id],
                "bound_at_position": 0,
                "trigger": "edge_backfill",
            }
            binding_policy = edge_payload.get("binding_policy")
            if isinstance(binding_policy, str):
                binding_payload["binding_policy"] = binding_policy
            supersedes_record_id = record_payload.get("supersedes_record_id")
            if isinstance(supersedes_record_id, str):
                binding_payload["supersedes_record_id"] = supersedes_record_id
            output.append(make_event("input_bound", binding_payload))
    return output


def _edge_payload_accepts_producer(
    projection: GraphProjection,
    edge: dict[str, Any],
    producer_node_id: str,
) -> bool:
    from_node_id = edge.get("from_node_id")
    if from_node_id == producer_node_id:
        return True
    if from_node_id != "*":
        return False
    expected_kind = edge.get("from_node_kind")
    if (
        isinstance(expected_kind, str)
        and node_kinds_view(projection).get(producer_node_id) != expected_kind
    ):
        return False
    expected_role = edge.get("from_node_role")
    if (
        isinstance(expected_role, str)
        and node_roles_view(projection).get(producer_node_id) != expected_role
    ):
        return False
    return True


def edge_backfill_producer_node_ids(
    projection: GraphProjection,
    edge: dict[str, Any],
    from_node_id: str,
) -> list[str]:
    if from_node_id != "*":
        return [from_node_id]
    return [
        node_id
        for node_id in sorted(node_kinds_view(projection))
        if _edge_payload_accepts_producer(projection, edge, node_id)
    ]


def reliable_plan_proposal_rejection_limit(
    projection: GraphProjection,
    context: PatchCommandContext,
) -> int | None:
    """Return the configured limit only for a root or successor reliable planner."""
    planner = node_payload_view(projection, context.proposed_by_node_id) or {}
    if (
        context.actor_role != "planner"
        or planner.get("kind") != "planner"
        or planner.get("role") == "gap_planner"
        or not isinstance(planner.get("reliable_plan_skeleton_id"), str)
    ):
        return None
    dynamic_feature = routine_snapshot_dynamic_feature_view(projection) or {}
    value = dynamic_feature.get("max_rejected_plan_proposals_per_planner")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def handle_submit_patch(
    invocation: CommandInvocation,
    payload: SubmitPatchCommand,
) -> list[EventEnvelope]:
    if not isinstance(invocation.context, PatchCommandContext):
        raise TypeError("submit_patch requires PatchCommandContext")
    return apply_patch_command(
        invocation.projection,
        invocation.events,
        payload,
        invocation.context,
        invocation.make_event,
    )


__all__ = [
    "apply_patch_command",
    "handle_submit_patch",
    "input_bound_events_for_edge",
    "node_created_event",
    "reliable_plan_proposal_rejection_limit",
]
