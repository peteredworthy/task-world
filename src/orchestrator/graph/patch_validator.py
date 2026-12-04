"""Pure graph patch validation helpers."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import posixpath
from typing import Any, cast

from pydantic import TypeAdapter

from orchestrator.config import RoutineOwnerId
from orchestrator.graph.command_bindings import (
    canonicalize_check_command_definition,
    is_known_check_command_binding,
    validate_check_command_binding,
)
from orchestrator.graph.contracts import (
    validate_edge_payload,
    validate_node_payload,
)
from orchestrator.graph.models import (
    EdgeProjection,
    EventEnvelope,
    PatchEnvelope,
    PatchOp,
    normalize_record_selector,
)
from orchestrator.graph.projection_queries import (
    cache_authority_binding,
    cache_authority_is_new_format,
    edges_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    node_states_view,
    node_task_regions_view,
    record_payloads_view,
    resource_claims_for_node,
    task_units_view,
    routine_snapshot_task_units_enabled,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.retry_policy import (
    DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS,
    EXECUTABLE_NODE_KINDS,
)
from orchestrator.graph.semantic_applicability import classify_write_worker_semantics
from orchestrator.graph.reliable_plan_policy import (
    semantic_stage_diagnostics,
    validate_reliable_plan_topology,
    validate_semantic_stage_invariants,
)


@dataclass(frozen=True)
class PatchValidationResult:
    accepted: bool
    rejection_reason: str | None = None
    diagnostics: dict[str, Any] | None = None
    conflicting_events: list[EventEnvelope] = field(default_factory=lambda: [])
    read_set_diff: dict[str, Any] | None = None


INVALIDATING_NODE_STATES = {"retired", "cancelled"}
INVALIDATING_RUN_STATES = {"cancelling", "cancelled", "failed"}
INVALIDATING_EVENT_TYPES = {
    "requirement_revision_recorded",
    "node_authority_changed",
    "plan_region_marked_suspect",
    "graph_patch_accepted",
}
KNOWN_OPS = {
    "create_node",
    "create_edge",
    "retire_node",
    "create_revision_attempt",
    "create_appeal",
    "create_gate",
    "set_resource_claims",
    "set_allowed_actions",
    "mark_plan_region_suspect",
}
PLANNER_OPS = KNOWN_OPS - {"create_gate"}
ALLOWED_BY_ROLE = {
    "planner": PLANNER_OPS,
    "gap_planner": PLANNER_OPS,
    "oversight": KNOWN_OPS,
    "human": KNOWN_OPS,
    "controller": KNOWN_OPS,
}
MODE_RANK = {"read": 0, "write": 1, "graph_write": 2, "review_write": 3}
RESOURCE_CLAIM_MODES = {"read", "write", "external", "graph_write", "review_write"}
RUNNING_STATES = {"running", "leased"}
ROLE_REQUIRED_EXECUTABLE_NODE_KINDS = {"worker", "verifier", "check", "planner"}
PLANNER_SUCCESSOR_PORTS = {
    "region_summary",
    "accepted_file_state",
    "outstanding_failures",
    "session_carryover",
    "semantic_artifact",
    "verification_report",
    "plan_verification_report",
    "routine_snapshot",
}

_PATCH_NODE_SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    "create_node": (("node", "worker"),),
    "create_gate": (("node", "gate"),),
    "create_appeal": (("node", "appeal"),),
    "create_revision_attempt": (("worker_node", "worker"), ("verifier_node", "verifier")),
}


def classify_event(event: EventEnvelope) -> str:
    """Classify whether an event can invalidate a stale patch read-set."""
    if event.event_type == "node_state_changed":
        new_state = event.payload.get("new_state")
        if isinstance(new_state, str) and new_state in INVALIDATING_NODE_STATES:
            return "invalidating"
    if event.event_type == "run_lifecycle_changed":
        to_state = event.payload.get("to_state")
        if isinstance(to_state, str) and to_state in INVALIDATING_RUN_STATES:
            return "invalidating"
    if event.event_type in INVALIDATING_EVENT_TYPES:
        return "invalidating"
    return "neutral"


def op_read_set(op: dict[str, Any]) -> set[str]:
    """Return graph object ids that a patch operation semantically depends on."""
    op_name = op.get("op")
    if op_name == "create_node":
        return set()
    if op_name == "create_edge":
        return _string_values(op.get("from_node_id"), op.get("to_node_id"))
    if op_name == "retire_node":
        return _string_values(op.get("node_id"))
    if op_name == "create_revision_attempt":
        return _string_values(op.get("task_region_id"), op.get("failed_candidate_id"))
    if op_name == "create_appeal":
        return _string_values(op.get("appealed_node_id"))
    if op_name == "create_gate":
        return _string_values_from_iterable(op.get("predecessor_node_ids"))
    if op_name in {"set_resource_claims", "set_allowed_actions"}:
        return _string_values(op.get("node_id"))
    if op_name == "mark_plan_region_suspect":
        return _string_values_from_iterable(op.get("region_node_ids"))
    return set()


def normalize_patch_nodes(
    patch: PatchEnvelope,
    projection: GraphProjection,
    events: Sequence[EventEnvelope] = (),
) -> PatchEnvelope:
    """Return the canonical node representation used by validation and events.

    Patch ingress never infers a worker effect contract. Structural defaults,
    authority normalization, cache authority, and deterministic check bindings
    are applied once here for every operation capable of emitting a node.
    """
    normalized_ops: list[dict[str, Any]] = []
    proposer = node_payload_view(projection, patch.proposed_by_node_id) or {}
    region_owners: dict[str, tuple[str, str]] = {}
    raw_ops = [raw_op.model_dump(mode="json", exclude_none=True) for raw_op in patch.ops]
    # Explicit ownership in any member of a new region owns its companions,
    # independent of operation order (for example a verifier before its worker).
    for op in raw_ops:
        for node_key, _ in _PATCH_NODE_SPECS.get(str(op.get("op")), ()):
            raw_node = op.get(node_key)
            node = cast(dict[str, Any], raw_node) if isinstance(raw_node, dict) else {}
            region = node.get("task_region_id", op.get("task_region_id"))
            step = node.get("step_id", op.get("step_id"))
            task = node.get("task_id", op.get("task_id"))
            if isinstance(region, str) and isinstance(step, str) and isinstance(task, str):
                owner = (step, task)
                if region_owners.setdefault(region, owner) != owner:
                    raise ValueError("task region must have one explicit step_id/task_id owner")
    for op in raw_ops:
        op_name = op.get("op")
        specs = _PATCH_NODE_SPECS.get(str(op_name), ())
        for node_key, default_kind in specs:
            raw_node = op.get(node_key)
            if op_name == "create_node" and not isinstance(raw_node, dict):
                continue
            raw_node = dict(cast(dict[str, Any], raw_node)) if isinstance(raw_node, dict) else {}
            region = raw_node.get("task_region_id", op.get("task_region_id"))
            if isinstance(region, str) and region in region_owners:
                owner = region_owners[region]
                raw_node.setdefault("step_id", owner[0])
                raw_node.setdefault("task_id", owner[1])
                op[node_key] = raw_node
            default_node_id: str | None = None
            if op_name == "create_revision_attempt":
                task_region_id = op.get("task_region_id")
                region = task_region_id if isinstance(task_region_id, str) else "revision"
                default_node_id = f"{default_kind}-revision-{region}"
            op[node_key] = normalize_patch_node_payload(
                projection,
                op,
                node_key=node_key,
                default_kind=default_kind,
                default_node_id=default_node_id,
                events=events,
                owner_step_id=proposer.get("step_id"),
            )
            node = op[node_key]
            region_id = node.get("task_region_id")
            if isinstance(region_id, str):
                owner = (node["step_id"], node["task_id"])
                previous = region_owners.setdefault(region_id, owner)
                if previous != owner:
                    raise ValueError("task region must have one explicit step_id/task_id owner")
                if any(
                    other_region != region_id and other_owner == owner
                    for other_region, other_owner in region_owners.items()
                ):
                    raise ValueError("explicit task owner must belong to one task region")
        normalized_ops.append(op)
    return patch.model_copy(
        update={"ops": [PatchOp.model_validate(op) for op in normalized_ops]},
        deep=True,
    )


def iter_patch_node_payloads(
    ops: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, dict[str, Any]]]:
    nodes: list[tuple[str, str, dict[str, Any]]] = []
    for op in ops:
        op_name = op.get("op")
        if not isinstance(op_name, str):
            continue
        for node_key, _default_kind in _PATCH_NODE_SPECS.get(op_name, ()):
            node = op.get(node_key)
            if isinstance(node, dict):
                nodes.append((op_name, node_key, cast(dict[str, Any], node)))
    return nodes


def patch_node_default_kind(op_name: str, node_key: str) -> str | None:
    """Return the structural default kind for a patch operation's node field."""
    return dict(_PATCH_NODE_SPECS.get(op_name, ())).get(node_key)


def normalize_patch_node_payload(
    projection: GraphProjection,
    op: Mapping[str, Any],
    *,
    node_key: str,
    default_kind: str,
    default_node_id: str | None = None,
    events: Sequence[EventEnvelope] = (),
    owner_step_id: object = None,
) -> dict[str, Any]:
    """Normalize one patch-created node without granting missing authority."""
    raw_node = op.get(node_key)
    node = dict(cast(Mapping[str, Any], raw_node)) if isinstance(raw_node, Mapping) else {}
    node_id = node.get("node_id")
    if not isinstance(node_id, str):
        for key in ("node_id", "gate_id", "appeal_node_id", "revision_node_id"):
            value = op.get(key)
            if isinstance(value, str):
                node_id = value
                break
    node["node_id"] = node_id if isinstance(node_id, str) else (default_node_id or default_kind)
    node.setdefault("kind", default_kind)
    node.setdefault("state", "planned")
    if node["kind"] in EXECUTABLE_NODE_KINDS:
        if node.get("max_attempts") == 0:
            raise ValueError("executable node max_attempts must be at least 1")
        node.setdefault("max_attempts", DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS)
        node.setdefault("attempt_number", 1)
    for key in (
        "task_region_id",
        "step_id",
        "task_id",
        "attempt_number",
        "candidate_id",
        "predecessor_node_ids",
        "appealed_node_id",
        "failed_candidate_id",
    ):
        if key in op and key not in node:
            node[key] = op[key]
    region_id = node.get("task_region_id")
    if isinstance(region_id, str):
        owners = {
            (existing.get("step_id"), existing.get("task_id"))
            for existing_id, existing_region in node_task_regions_view(projection).items()
            if existing_region == region_id
            and (existing := node_payload_view(projection, existing_id)) is not None
            and isinstance(existing.get("step_id"), str)
            and isinstance(existing.get("task_id"), str)
        }
        if len(owners) > 1:
            raise ValueError("task region has conflicting explicit owners")
        if owners:
            step_id, task_id = next(iter(owners))
            if any(
                node.get(key) is not None and node.get(key) != value
                for key, value in (("step_id", step_id), ("task_id", task_id))
            ):
                raise ValueError("task region must preserve its explicit step_id/task_id owner")
            node.update(step_id=step_id, task_id=task_id)
        else:
            if node.get("step_id") is None:
                node["step_id"] = (
                    owner_step_id if isinstance(owner_step_id, str) else "graph-generated"
                )
            if node.get("task_id") is None:
                node["task_id"] = region_id
        owner = TypeAdapter(tuple[RoutineOwnerId, RoutineOwnerId]).validate_python(
            (node["step_id"], node["task_id"])
        )
        if any(
            existing_region != region_id
            and (existing := node_payload_view(projection, existing_id)) is not None
            and (existing.get("step_id"), existing.get("task_id")) == owner
            for existing_id, existing_region in node_task_regions_view(projection).items()
        ):
            raise ValueError("explicit task owner must preserve its task region")
    _ensure_default_node_authority(node)
    is_new_format = cache_authority_is_new_format(projection)
    projected_hash = cache_authority_binding(projection).hash
    supplied_hash = node.get("cache_authority_hash")
    if supplied_hash is not None and (not is_new_format or supplied_hash != projected_hash):
        raise ValueError("dynamic node cache_authority_hash differs from routine snapshot")
    if is_new_format:
        node["cache_authority_hash"] = projected_hash
    canonicalize_check_command_definition(node, list(events), projection=projection)
    if node.get("kind") == "check":
        validate_check_command_binding(node, list(events), projection=projection)
    return node


def _ensure_default_node_authority(node: dict[str, Any]) -> None:
    if node.get("kind") != "worker":
        return
    raw_authority = node.get("authority")
    authority = (
        dict(cast(Mapping[str, Any], raw_authority)) if isinstance(raw_authority, Mapping) else {}
    )
    authority.setdefault(
        "allowed_actions",
        ["submit_records", "request_clarification", "raise_appeal"],
    )
    if node.get("access_mode") == "read_only":
        existing_claims = authority.get("resource_claims")
        has_ranked_claim = any(
            isinstance(claim.get("mode"), str) and claim["mode"] in MODE_RANK
            for claim in resource_claim_dicts(existing_claims)
        )
        if not has_ranked_claim:
            claims = (
                list(cast(Sequence[Any], existing_claims))
                if isinstance(existing_claims, list)
                else []
            )
            claims.append({"mode": "read", "scope": "repo", "paths": ["."]})
            authority["resource_claims"] = claims
    elif "resource_claims" not in authority:
        authority["resource_claims"] = [{"mode": "write", "scope": "repo", "paths": ["."]}]
    node["authority"] = authority


def validate_patch(
    patch: PatchEnvelope,
    current_position: int,
    events_since_base: list[EventEnvelope],
    projection: GraphProjection,
    actor_role: str,
) -> PatchValidationResult:
    try:
        patch = normalize_patch_nodes(patch, projection, events_since_base)
    except ValueError as exc:
        return PatchValidationResult(accepted=False, rejection_reason=str(exc))
    ops = [_op_to_dict(op) for op in patch.ops]
    proposing_node = node_payload_view(projection, patch.proposed_by_node_id) or {}
    reliable_plan_proposer = isinstance(
        proposing_node.get("reliable_plan_skeleton_id"), str
    ) and isinstance(proposing_node.get("reliable_plan_assignment_carrier"), dict)

    stale_result = _validate_staleness(patch, current_position, events_since_base, ops)
    if stale_result is not None:
        return stale_result

    allowed_ops = ALLOWED_BY_ROLE.get(actor_role, set())
    for op in ops:
        op_name = op.get("op")
        if not isinstance(op_name, str) or op_name not in KNOWN_OPS:
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"unknown op: {op_name}",
            )
        if op_name not in allowed_ops:
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"actor role {actor_role} cannot perform {op_name}",
            )

    # Existing units are fixed, including executables introduced by composite
    # patch operations. A later edge cannot silently add an evaluator outside
    # the unit region either.
    units = task_units_view(projection)
    members = {
        member_id: unit_id
        for unit_id, facts in units.items()
        for member_id in facts.unit.member_node_ids
    }
    states = node_states_view(projection)
    for _name, _key, node in iter_patch_node_payloads(ops):
        region_id = node.get("task_region_id")
        if region_id in units and node.get("kind") in EXECUTABLE_NODE_KINDS:
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"cannot add executable to existing task unit: {region_id}",
            )
    for op in ops:
        op_name = op.get("op")
        node_id = op.get("node_id")
        if op_name == "retire_node" and isinstance(node_id, str):
            region_id = node_task_regions_view(projection).get(node_id)
            if node_id in members or (
                region_id in units
                and node_kinds_view(projection).get(node_id) in EXECUTABLE_NODE_KINDS
            ):
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=f"cannot retire task unit executable: {node_id}",
                )
        if (
            op_name in {"set_resource_claims", "set_allowed_actions"}
            and node_id in members
            and states.get(node_id) == "submitted"
        ):
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"cannot change submitted task unit member: {node_id}",
            )
        if op_name == "create_edge":
            source = op.get("from_node_id")
            target = op.get("to_node_id")
            target_kind = next(
                (
                    node.get("kind")
                    for _, _, node in iter_patch_node_payloads(ops)
                    if node.get("node_id") == target
                ),
                node_kinds_view(projection).get(target) if isinstance(target, str) else None,
            )
            for endpoint in (source, target):
                if endpoint in members and states.get(endpoint) == "submitted":
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=f"cannot rewire submitted task unit member: {endpoint}",
                    )
            if source == "*":
                submitted_source = next(
                    (
                        member
                        for member in members
                        if states.get(member) == "submitted"
                        and (
                            op.get("from_node_kind") is None
                            or node_kinds_view(projection).get(member) == op.get("from_node_kind")
                        )
                        and (
                            op.get("from_node_role") is None
                            or node_roles_view(projection).get(member) == op.get("from_node_role")
                        )
                    ),
                    None,
                )
                if submitted_source is not None:
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=(
                            f"cannot rewire submitted task unit member: {submitted_source}"
                        ),
                    )
            if (
                op.get("dependency_type") == "state_dependency"
                and op.get("required", True) is not False
                and target in members
                and (source == "*" or (source in members and members[source] == members[target]))
            ):
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason="task unit members cannot depend on each other's completion",
                )
            if target in members and target in units[members[target]].unit.evaluator_node_ids:
                if op.get("to_port") in {"candidate", "candidate_under_test"}:
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=f"cannot rewire task unit evaluator candidate: {target}",
                    )
            if (
                routine_snapshot_task_units_enabled(projection)
                and source == "*"
                and op.get("from_port") == "candidate"
                and target_kind in {"verifier", "check"}
            ):
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason="candidate evaluator requires a concrete unit worker",
                )
            if source in members and op.get("from_port") == "candidate":
                unit = units[members[source]].unit
                if (
                    source == unit.worker_node_id
                    and target_kind in {"verifier", "check"}
                    and target not in unit.evaluator_node_ids
                ):
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=f"cannot add candidate evaluator to existing task unit: {source}",
                    )
            if target in members and op.get("from_port") == "candidate":
                unit = units[members[target]].unit
                if target in unit.evaluator_node_ids and source != unit.worker_node_id:
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=f"task unit evaluator cannot bind a different worker: {target}",
                    )

    for op in ops:
        op_name = op["op"]
        for claim in _op_resource_claim_dicts(op):
            shape_error = _resource_claim_shape_error(claim)
            if shape_error is not None:
                return PatchValidationResult(accepted=False, rejection_reason=shape_error)
        if op_name == "set_resource_claims":
            escalation_reason = _resource_claim_escalation_reason(op, projection)
            if escalation_reason is not None:
                return PatchValidationResult(accepted=False, rejection_reason=escalation_reason)
        elif op_name == "retire_node":
            node_id = op.get("node_id")
            retired_node = (
                node_payload_view(projection, node_id) if isinstance(node_id, str) else None
            ) or {}
            reliable_finalization_replacement = reliable_plan_proposer and retired_node.get(
                "semantic_stage"
            ) in {"final_acceptance", "final_audit", "final_gate"}
            if (
                actor_role == "gap_planner"
                and isinstance(node_id, str)
                and node_kinds_view(projection).get(node_id) in {"worker", "verifier", "check"}
                and not reliable_finalization_replacement
            ):
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=f"gap planner cannot retire executable node: {node_id}",
                )
            if (
                isinstance(node_id, str)
                and node_states_view(projection).get(node_id) in RUNNING_STATES
            ):
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=f"cannot retire active node: {node_id}",
                )
        elif op_name == "create_edge":
            target_node_id = op.get("to_node_id")
            if isinstance(target_node_id, str):
                target_state = node_states_view(projection).get(target_node_id)
                if target_state in RUNNING_STATES | {"completed"}:
                    return PatchValidationResult(
                        accepted=False,
                        rejection_reason=(
                            f"cannot add edge {op.get('edge_id')} to active or completed node: "
                            f"{target_node_id} ({target_state})"
                        ),
                    )
    seen_created_node_ids: set[str] = set()
    existing_node_ids = set(node_kinds_view(projection))
    for _op_name, _node_key, typed_node in iter_patch_node_payloads(ops):
        node_id = typed_node.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            continue
        if node_id in seen_created_node_ids or node_id in existing_node_ids:
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"duplicate node id: {node_id}",
            )
        seen_created_node_ids.add(node_id)
    for op_name, node_key, typed_node in iter_patch_node_payloads(ops):
        expected_kind = dict(_PATCH_NODE_SPECS[op_name])[node_key]
        kind = typed_node.get("kind")
        role = typed_node.get("role")
        if kind in {"gate", "human_gate"} and role == "step_gate" and actor_role != "controller":
            return PatchValidationResult(
                accepted=False,
                rejection_reason=(f"{actor_role} cannot create controller-owned step_gate nodes"),
            )
        if (
            kind in {"artifact", "routine_snapshot"}
            and role in {"context_source", "routine_snapshot"}
            and actor_role != "controller"
        ):
            return PatchValidationResult(
                accepted=False,
                rejection_reason=(f"{actor_role} cannot create controller-owned {role} nodes"),
            )
        if op_name != "create_node" and kind != expected_kind:
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"{op_name} {node_key} must have kind {expected_kind}",
            )
        contract_error = validate_node_payload(typed_node)
        if contract_error is not None:
            return PatchValidationResult(accepted=False, rejection_reason=contract_error)
        role = typed_node.get("role")
        if actor_role == "gap_planner":
            gap_planner_error = _validate_gap_planner_node(
                typed_node,
                reliable_plan=reliable_plan_proposer,
            )
            if gap_planner_error is not None:
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=gap_planner_error,
                )
        if kind in ROLE_REQUIRED_EXECUTABLE_NODE_KINDS and not isinstance(role, str):
            return PatchValidationResult(
                accepted=False,
                rejection_reason=f"executable node requires role: {kind}",
            )
        if kind == "worker":
            worker_contract_error = _validate_worker_contract(typed_node)
            if worker_contract_error is not None:
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=worker_contract_error,
                )
        if kind == "check":
            check_command_error = _validate_check_command(typed_node, actor_role)
            if check_command_error is not None:
                return PatchValidationResult(
                    accepted=False,
                    rejection_reason=check_command_error,
                )

    topology_error = _validate_typed_topology(ops, projection, patch.patch_id)
    if topology_error is not None:
        reason, diagnostics = topology_error
        return PatchValidationResult(
            accepted=False,
            rejection_reason=reason,
            diagnostics=diagnostics,
        )

    cycle_error = _validate_no_forbidden_cycles(ops, projection)
    if cycle_error is not None:
        return PatchValidationResult(accepted=False, rejection_reason=cycle_error)

    poison_error = _validate_no_poisoned_final_invariant_edges(ops, projection)
    if poison_error is not None:
        return PatchValidationResult(accepted=False, rejection_reason=poison_error)

    planner_successor_error = _validate_planner_successor_bindings(ops)
    if planner_successor_error is not None:
        return PatchValidationResult(accepted=False, rejection_reason=planner_successor_error)

    dynamic_region_error = _validate_dynamic_region_dependencies(ops, actor_role, projection)
    if dynamic_region_error is not None:
        return PatchValidationResult(accepted=False, rejection_reason=dynamic_region_error)

    semantic_stage_error = validate_semantic_stage_invariants(
        ops,
        projection,
        actor_role,
        proposed_by_node_id=patch.proposed_by_node_id,
    )
    if semantic_stage_error is not None:
        return PatchValidationResult(
            accepted=False,
            rejection_reason=semantic_stage_error,
            diagnostics=semantic_stage_diagnostics(patch.patch_id, ops, projection),
        )

    reliable_plan_edge_facts = {
        str(edge.get("edge_id")): _edge_schema_facts(
            edge,
            _concrete_node_payload(str(edge.get("from_node_id")), ops, projection),
            _concrete_node_payload(str(edge.get("to_node_id")), ops, projection),
        )
        for edge in ops
        if edge.get("op") == "create_edge"
    }
    reliable_plan_error = validate_reliable_plan_topology(
        patch,
        ops,
        projection,
        edge_facts_by_id=reliable_plan_edge_facts,
    )
    if reliable_plan_error is not None:
        reason, diagnostics = reliable_plan_error
        return PatchValidationResult(
            accepted=False,
            rejection_reason=reason,
            diagnostics=diagnostics,
        )

    return PatchValidationResult(accepted=True)


def _validate_typed_topology(
    ops: list[dict[str, Any]],
    projection: GraphProjection,
    patch_id: str,
) -> tuple[str, dict[str, Any] | None] | None:
    created_nodes: dict[str, tuple[str, str | None]] = {}
    seen_node_ids: set[str] = set()
    seen_edge_ids: set[str] = set()

    for op in ops:
        op_name = op.get("op")
        if op_name == "create_node" and not isinstance(op.get("node"), dict):
            return "create_node requires node payload", None
        if op_name == "create_edge":
            edge_id = op.get("edge_id")
            if not isinstance(edge_id, str) or not edge_id:
                return "create_edge requires edge_id", None
            if edge_id in seen_edge_ids or edge_id in edges_view(projection):
                return f"duplicate edge id: {edge_id}", None
            seen_edge_ids.add(edge_id)

    for op_name, node_key, node in iter_patch_node_payloads(ops):
        duplicate_error = _register_created_node(
            node,
            created_nodes,
            seen_node_ids,
            projection,
            missing_message=f"{op_name} {node_key} requires node_id",
        )
        if duplicate_error is not None:
            return duplicate_error, None

    for op in ops:
        if op.get("op") != "create_edge":
            continue
        edge = op
        edge_id = edge.get("edge_id")
        from_node_id = edge.get("from_node_id")
        to_node_id = edge.get("to_node_id")
        if not isinstance(edge_id, str) or not edge_id:
            return "create_edge requires edge_id", None
        if not isinstance(from_node_id, str) or not from_node_id:
            return f"edge {edge_id} requires from_node_id", None
        if not isinstance(to_node_id, str) or not to_node_id:
            return f"edge {edge_id} requires to_node_id", None

        if from_node_id == "*":
            source = _producer_class_contract_identity(edge)
            if source is None:
                return f"edge {edge_id} producer-class source requires from_node_kind", None
            source_payload = None
        else:
            source = _node_contract_identity(from_node_id, created_nodes, projection)
            if source is None:
                suggestions = _known_record_producers_for_edge(edge, projection)
                suffix = (
                    f"; known matching producers: [{', '.join(suggestions)}]" if suggestions else ""
                )
                return (
                    f"edge {edge_id} references unknown source node: {from_node_id}{suffix}",
                    None,
                )
            source_payload = _concrete_node_payload(from_node_id, ops, projection)
        target = _node_contract_identity(to_node_id, created_nodes, projection)
        if target is None:
            return f"edge {edge_id} references unknown target node: {to_node_id}", None
        target_payload = _concrete_node_payload(to_node_id, ops, projection)

        concrete_port_error = _concrete_declared_port_error(
            patch_id=patch_id,
            edge=edge,
            source_node_id=from_node_id,
            source_payload=source_payload,
            source_port=edge.get("from_port"),
            target_node_id=to_node_id,
            target_payload=target_payload,
            target_port=edge.get("to_port"),
        )
        if concrete_port_error is not None:
            return concrete_port_error

        contract_error = validate_edge_payload(
            edge,
            source_kind=source[0],
            source_role=source[1],
            target_kind=target[0],
            target_role=target[1],
        )
        if contract_error is not None:
            return contract_error, _edge_diagnostics(
                patch_id,
                "edge_schema_or_port_contract",
                edge,
                source_payload,
                target_payload,
            )

    return None


def _edge_diagnostics(
    patch_id: str,
    invariant: str,
    edge: dict[str, Any],
    source_payload: dict[str, Any] | None,
    target_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Render stable, actionable topology facts without parsing error text."""
    facts = _edge_schema_facts(edge, source_payload, target_payload)
    return {
        "patch_id": patch_id,
        "invariant": invariant,
        "edge_id": edge.get("edge_id"),
        "source_node_id": edge.get("from_node_id"),
        "source_port": edge.get("from_port"),
        "target_node_id": edge.get("to_node_id"),
        "target_port": edge.get("to_port"),
        **facts,
        "source_ports": _declared_port_diagnostics(source_payload, "outputs"),
        "target_ports": _declared_port_diagnostics(target_payload, "inputs"),
    }


def _known_record_producers_for_edge(
    edge: dict[str, Any],
    projection: GraphProjection,
) -> list[str]:
    source_port = edge.get("from_port")
    selector = edge.get("accepted_record_selector")
    typed_selector = cast(dict[str, Any], selector) if isinstance(selector, dict) else {}
    expected_schema = typed_selector.get("schema")
    expected_record_type = typed_selector.get("record_type")
    producers: set[str] = set()
    for record in record_payloads_view(projection).values():
        record_port = record.get("producer_port") or record.get("port")
        if isinstance(source_port, str) and record_port != source_port:
            continue
        if isinstance(expected_schema, str) and record.get("schema") != expected_schema:
            continue
        if (
            isinstance(expected_record_type, str)
            and record.get("record_type") != expected_record_type
        ):
            continue
        producer_node_id = record.get("producer_node_id")
        if isinstance(producer_node_id, str):
            producers.add(producer_node_id)
    return sorted(producers)


def _edge_schema_facts(
    edge: dict[str, Any],
    source_payload: dict[str, Any] | None,
    target_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return stable schema facts shared by every typed edge rejection."""
    requested = {item for item in cast(list[Any], edge.get("schemas", [])) if isinstance(item, str)}
    selector = edge.get("accepted_record_selector")
    if isinstance(selector, dict):
        selector_schema = cast(dict[str, Any], selector).get("schema")
        if isinstance(selector_schema, str):
            requested.add(selector_schema)
    source_declared = _schemas_for_declared_port(source_payload, "outputs", edge.get("from_port"))
    target_declared = _schemas_for_declared_port(target_payload, "inputs", edge.get("to_port"))
    accepted = requested & source_declared & target_declared
    declared = source_declared | target_declared
    return {
        # ``edge_schemas`` is retained for read-model compatibility while the
        # named facts make failures actionable without parsing prose.
        "edge_schemas": sorted(requested),
        "requested_schemas": sorted(requested),
        "declared_source_schemas": sorted(source_declared),
        "declared_target_schemas": sorted(target_declared),
        "declared_schemas": sorted(declared),
        "accepted_schemas": sorted(accepted),
        "missing_schemas": sorted(requested - declared),
        "incompatible_schemas": sorted(requested - accepted),
    }


def _schemas_for_declared_port(
    payload: dict[str, Any] | None,
    field_name: str,
    port: Any,
) -> set[str]:
    if payload is None or not isinstance(port, str):
        return set()
    raw_ports = payload.get(field_name)
    if not isinstance(raw_ports, list):
        return set()
    schemas: set[str] = set()
    for raw in cast(list[Any], raw_ports):
        if not isinstance(raw, dict):
            continue
        item = cast(dict[str, Any], raw)
        if item.get("port") != port:
            continue
        schema = item.get("schema")
        if isinstance(schema, str):
            schemas.add(schema)
        raw_schemas = item.get("schemas")
        if isinstance(raw_schemas, list):
            schemas.update(
                value for value in cast(list[Any], raw_schemas) if isinstance(value, str)
            )
    return schemas


def _declared_port_diagnostics(
    payload: dict[str, Any] | None,
    field_name: str,
) -> list[dict[str, Any]]:
    if payload is None or not isinstance(payload.get(field_name), list):
        return []
    return [
        {
            "port": item.get("port"),
            "schema": item.get("schema"),
            "schemas": item.get("schemas"),
            "required": item.get("required"),
        }
        for raw in cast(list[Any], payload[field_name])
        if isinstance(raw, dict)
        for item in [cast(dict[str, Any], raw)]
    ]


def _concrete_node_payload(
    node_id: str,
    ops: list[dict[str, Any]],
    projection: GraphProjection,
) -> dict[str, Any] | None:
    for _op_name, _node_key, node in iter_patch_node_payloads(ops):
        if node.get("node_id") == node_id:
            return node
    return node_payload_view(projection, node_id)


def _concrete_declared_port_error(
    *,
    patch_id: str,
    edge: dict[str, Any],
    source_node_id: str,
    source_payload: dict[str, Any] | None,
    source_port: Any,
    target_node_id: str,
    target_payload: dict[str, Any] | None,
    target_port: Any,
) -> tuple[str, dict[str, Any]] | None:
    edge_id = cast(str, edge["edge_id"])
    for node_id, payload, field_name, port, direction in (
        (source_node_id, source_payload, "outputs", source_port, "source"),
        (target_node_id, target_payload, "inputs", target_port, "target"),
    ):
        if payload is None:
            continue
        raw_ports = payload.get(field_name)
        if not isinstance(raw_ports, list):
            continue
        declared_names: set[str] = set()
        for item in cast(list[Any], raw_ports):
            if not isinstance(item, dict):
                continue
            typed_item = cast(dict[str, Any], item)
            declared_port = typed_item.get("port")
            if isinstance(declared_port, str):
                declared_names.add(declared_port)
        declared = sorted(declared_names)
        if isinstance(port, str) and port in declared:
            continue
        diagnostics = {
            "patch_id": patch_id,
            "invariant": "edge_concrete_declared_port",
            "edge_id": edge_id,
            "source_node_id": source_node_id,
            "source_port": source_port,
            "target_node_id": target_node_id,
            "target_port": target_port,
            "node_id": node_id,
            "direction": direction,
            "port": port,
            "declared_ports": declared,
            **_edge_schema_facts(edge, source_payload, target_payload),
        }
        return (
            f"patch {patch_id} edge {edge_id} references nonexistent concrete "
            f"{direction} port {node_id}.{port}; declared ports: {', '.join(declared) or '<none>'}",
            diagnostics,
        )
    return None


def _register_created_node(
    node: dict[str, Any],
    created_nodes: dict[str, tuple[str, str | None]],
    seen_node_ids: set[str],
    projection: GraphProjection,
    *,
    missing_message: str,
    default_kind: str | None = None,
) -> str | None:
    node_id = node.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        return missing_message
    if node_id in seen_node_ids or node_id in node_kinds_view(projection):
        return f"duplicate node id: {node_id}"
    seen_node_ids.add(node_id)
    kind = node.get("kind")
    if not isinstance(kind, str):
        kind = default_kind
    if isinstance(kind, str):
        role = node.get("role")
        created_nodes[node_id] = (kind, role if isinstance(role, str) else None)
    return None


def _producer_class_contract_identity(edge: dict[str, Any]) -> tuple[str, str | None] | None:
    kind = edge.get("from_node_kind")
    if not isinstance(kind, str) or not kind:
        return None
    role = edge.get("from_node_role")
    return kind, role if isinstance(role, str) else None


def _node_contract_identity(
    node_id: str,
    created_nodes: dict[str, tuple[str, str | None]],
    projection: GraphProjection,
) -> tuple[str, str | None] | None:
    created = created_nodes.get(node_id)
    if created is not None:
        return created
    kind = node_kinds_view(projection).get(node_id)
    if not isinstance(kind, str):
        return None
    role = node_roles_view(projection).get(node_id)
    return (kind, role if isinstance(role, str) else None)


def _validate_gap_planner_node(node: dict[str, Any], *, reliable_plan: bool = False) -> str | None:
    kind = node.get("kind")
    if kind == "planner":
        if reliable_plan and (
            (node.get("role") == "planner" and node.get("semantic_stage") == "successor_planning")
            or node.get("role") == "gap_planner"
        ):
            # Reliable-plan topology validation below constrains both planner
            # forms to the exact controller-completed continuation count.  A
            # corrective patch needs its passed-evidence successor and its
            # failed-evidence recovery branch in the same atomic patch.
            return None
        return "gap planner cannot create planner successor"
    reliable_corrective_or_finalization = reliable_plan and node.get("semantic_stage") in {
        "corrective_work",
        "final_acceptance",
        "final_audit",
    }
    if kind in {"worker", "verifier", "check"} and not (
        node.get("task_region_id") == "corrective_work_region"
        or reliable_corrective_or_finalization
    ):
        return "gap planner executable nodes must target corrective_work_region"
    return None


def _validate_worker_contract(node: dict[str, Any]) -> str | None:
    node_id = node.get("node_id")

    objective = node.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        return f"worker node requires objective: {node_id}"

    access_mode = node.get("access_mode")
    if access_mode is None:
        return f"worker node requires access_mode: {node_id}"
    if access_mode not in ("read_only", "write"):
        return f"worker node access_mode must be read_only or write: {node_id}"

    effect_contract = node.get("effect_contract")
    if effect_contract not in ("read_only_semantic", "effectful_write"):
        return f"worker node requires a valid effect_contract: {node_id}"
    expected_effect_contract = (
        "read_only_semantic" if access_mode == "read_only" else "effectful_write"
    )
    if effect_contract != expected_effect_contract:
        return f"worker node effect_contract conflicts with access_mode: {node_id}"

    acceptance = node.get("acceptance")
    if not acceptance:
        return f"worker node requires acceptance: {node_id}"
    if not isinstance(acceptance, list) or not all(
        isinstance(item, str) and item.strip() for item in cast(list[Any], acceptance)
    ):
        return f"worker node acceptance must be a list of non-empty strings: {node_id}"

    override_justification = node.get("access_mode_override_justification")
    has_override = override_justification is not None
    if has_override and (
        not isinstance(override_justification, str) or not override_justification.strip()
    ):
        return f"access_mode_override_justification must be a non-empty string: {node_id}"

    role = node.get("role")
    is_discovery_write = role == "discovery" and access_mode == "write"
    if is_discovery_write:
        return (
            "discovery worker cannot declare access_mode write; "
            f"use a separate effectful artifact-writer region: {node_id}"
        )
    if has_override:
        return (
            f"access_mode_override_justification cannot grant repository write authority: {node_id}"
        )

    if access_mode == "read_only":
        authority = node.get("authority")
        raw_claims = (
            cast(dict[str, Any], authority).get("resource_claims")
            if isinstance(authority, dict)
            else None
        )
        for claim in resource_claim_dicts(raw_claims):
            mode = claim.get("mode")
            rank = MODE_RANK.get(mode) if isinstance(mode, str) else None
            if rank is not None and rank > MODE_RANK["read"]:
                return f"read_only worker cannot claim {mode} authority: {node_id}"

    return None


def _validate_check_command(node: dict[str, Any], actor_role: str) -> str | None:
    hidden_oracle_command = node.get("hidden_oracle_command")
    if isinstance(hidden_oracle_command, str) and hidden_oracle_command.strip():
        if actor_role in {"planner", "gap_planner"}:
            node_id = node.get("node_id")
            if isinstance(node_id, str):
                return f"check node cannot expose hidden_oracle_command; use command_binding: {node_id}"
            return "check node cannot expose hidden_oracle_command; use command_binding"
        return None

    command_definition = node.get("command_definition")
    if isinstance(command_definition, dict):
        return None

    command_binding = node.get("command_binding")
    if is_known_check_command_binding(command_binding):
        return None

    node_id = node.get("node_id")
    if isinstance(node_id, str):
        return (
            "check node requires command_definition, hidden_oracle_command, "
            f"or command_binding: {node_id}"
        )
    return "check node requires command_definition, hidden_oracle_command, or command_binding"


def _validate_no_forbidden_cycles(
    ops: list[dict[str, Any]],
    projection: GraphProjection,
) -> str | None:
    adjacency: dict[str, set[str]] = {}
    patch_nodes: set[str] = set()

    for edge in edges_view(projection).values():
        source = edge.from_node_id
        target = edge.to_node_id
        adjacency.setdefault(source, set()).add(target)

    for op in ops:
        if op.get("op") != "create_edge":
            continue
        source = op.get("from_node_id")
        target = op.get("to_node_id")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        adjacency.setdefault(source, set()).add(target)
        patch_nodes.update((source, target))

    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(node_id: str, path: list[str]) -> list[str] | None:
        if node_id in visiting:
            cycle_start = path.index(node_id) if node_id in path else 0
            return path[cycle_start:]
        if node_id in visited:
            return None
        visiting.add(node_id)
        for next_node_id in sorted(adjacency.get(node_id, set())):
            cycle = visit(next_node_id, [*path, next_node_id])
            if cycle is not None:
                return cycle
        visiting.remove(node_id)
        visited.add(node_id)
        return None

    for node_id in sorted(adjacency):
        cycle = visit(node_id, [node_id])
        if cycle is None:
            continue
        if patch_nodes.isdisjoint(cycle):
            continue
        return f"graph patch would create forbidden cycle: {' -> '.join(cycle)}"
    return None


def _validate_planner_successor_bindings(ops: list[dict[str, Any]]) -> str | None:
    successor_ids: set[str] = set()
    rework_sources: dict[str, str] = {}
    required_ports_by_successor: dict[str, set[str]] = {}
    for _op_name, _node_key, typed_node in iter_patch_node_payloads(ops):
        if typed_node.get("kind") != "planner" or typed_node.get("role") != "planner":
            continue
        node_id = typed_node.get("node_id")
        if not isinstance(node_id, str):
            continue
        successor_ids.add(node_id)
        if isinstance(typed_node.get("accepted_plan_amendment_record_id"), str) and isinstance(
            typed_node.get("recovery_of_record_id"), str
        ):
            rework_sources[node_id] = cast(str, typed_node["recovery_of_record_id"])
        required_ports_by_successor[node_id] = {
            str(port.get("port"))
            for port in _port_dicts(typed_node.get("inputs"))
            if port.get("required") is not False and isinstance(port.get("port"), str)
        }

    if not successor_ids:
        return None

    selector_ports_by_successor: dict[str, set[str]] = {node_id: set() for node_id in successor_ids}
    for op in ops:
        if op.get("op") != "create_edge":
            continue
        to_node_id = op.get("to_node_id")
        to_port = op.get("to_port")
        if not isinstance(to_node_id, str) or to_node_id not in successor_ids:
            continue
        exact_rework = (
            to_port == "verification_evidence"
            and to_node_id in rework_sources
            and isinstance(op.get("accepted_record_selector"), dict)
            and cast(dict[str, Any], op["accepted_record_selector"]).get("record_id")
            == rework_sources[to_node_id]
            and cast(dict[str, Any], op["accepted_record_selector"]).get("record_type")
            == "verification_report"
            and cast(dict[str, Any], op["accepted_record_selector"]).get("outcome") == "failed"
        )
        if not exact_rework and (
            not isinstance(to_port, str)
            or (to_port not in PLANNER_SUCCESSOR_PORTS and not to_port.startswith("requirement_"))
        ):
            return f"invalid planner successor input port: {to_port}"
        if not _has_selector_for_port(op, cast(str, to_port)):
            return f"planner successor input requires selector: {to_port}"
        selector_ports_by_successor[to_node_id].add(cast(str, to_port))

    for node_id, required_ports in required_ports_by_successor.items():
        missing = sorted(required_ports - selector_ports_by_successor[node_id])
        if missing:
            return f"planner successor missing selector-bound inputs: {', '.join(missing)}"
    return None


def _validate_dynamic_region_dependencies(
    ops: list[dict[str, Any]],
    actor_role: str,
    projection: GraphProjection,
) -> str | None:
    created_nodes = _created_nodes_by_id(ops)

    if not created_nodes:
        return None

    incoming_ports = _required_incoming_ports_by_node(ops, set(created_nodes))
    all_edges = [edge.model_dump(mode="json") for edge in edges_view(projection).values()]
    all_edges.extend(op for op in ops if op.get("op") == "create_edge")
    for node_id, node in created_nodes.items():
        kind = node.get("kind")
        role = node.get("role")
        ports = incoming_ports.get(node_id, set())
        write_applicability = classify_write_worker_semantics(
            node_id,
            node,
            projection,
            edges=all_edges,
            nodes=created_nodes,
        )
        exact_correction = write_applicability in {
            "semantic_plan_revision",
            "declared_batch_correction",
        }
        if (
            kind == "planner"
            and role == "gap_planner"
            and ports.isdisjoint({"verification_evidence", "verification_report"})
        ):
            return "gap planner requires verification input edge"
        if (
            actor_role not in {"gap_planner", "human"}
            and _is_corrective_worker(node_id, node)
            and not exact_correction
            and "classified_gap" not in ports
        ):
            return "corrective worker requires classified_gap input edge"
        if (
            actor_role != "human"
            and kind == "worker"
            and node.get("semantic_stage") == "corrective_work"
            and not exact_correction
        ):
            if "verification_report" not in ports:
                return "corrective worker requires exact failed verification_report input edge"
            if "check_result" not in ports:
                return "corrective worker requires exact failed check_result input edge"
        if (
            kind == "check"
            and role == "invariant_gate"
            and ports.isdisjoint({"verification_evidence", "verification_report"})
        ):
            return "invariant check requires verification input edge"
    return None


def _validate_no_poisoned_final_invariant_edges(
    ops: list[dict[str, Any]],
    projection: GraphProjection,
) -> str | None:
    created_nodes = _created_nodes_by_id(ops)
    edge_ops = [op for op in ops if op.get("op") == "create_edge"]
    existing_edges = edges_view(projection).values()

    for edge in edge_ops:
        if not _is_required_passed_verification_edge(edge):
            continue
        from_node_id = edge.get("from_node_id")
        to_node_id = edge.get("to_node_id")
        if not isinstance(from_node_id, str) or not isinstance(to_node_id, str):
            continue
        from_kind, _from_role = _node_kind_role(from_node_id, created_nodes, projection)
        to_kind, to_role = _node_kind_role(to_node_id, created_nodes, projection)
        if from_kind != "verifier" or to_kind != "check" or to_role != "invariant_gate":
            continue
        if any(
            _is_failed_verification_projection(candidate, from_node_id)
            for candidate in existing_edges
        ) or any(
            _is_failed_verification_continuation(candidate, from_node_id) for candidate in edge_ops
        ):
            return (
                f"required pass-gated final invariant edge from verifier {from_node_id} "
                "is poisoned by a failure continuation"
            )
    return None


def _created_nodes_by_id(ops: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    created_nodes: dict[str, dict[str, Any]] = {}
    for _op_name, _node_key, typed_node in iter_patch_node_payloads(ops):
        node_id = typed_node.get("node_id")
        if isinstance(node_id, str):
            created_nodes[node_id] = typed_node
    return created_nodes


def _node_kind_role(
    node_id: str,
    created_nodes: dict[str, dict[str, Any]],
    projection: GraphProjection,
) -> tuple[str | None, str | None]:
    created = created_nodes.get(node_id)
    if created is not None:
        kind = created.get("kind")
        role = created.get("role")
        return (
            kind if isinstance(kind, str) else None,
            role if isinstance(role, str) else None,
        )
    return node_kinds_view(projection).get(node_id), node_roles_view(projection).get(node_id)


def _is_required_passed_verification_edge(edge: dict[str, Any]) -> bool:
    if edge.get("from_port") != "verification_report":
        return False
    if edge.get("to_port") not in {
        "verification_evidence",
        "verification_report",
        "plan_verification_report",
    }:
        return False
    if edge.get("required") is False:
        return False
    return _selector_outcome(edge) == "passed"


def _is_failed_verification_continuation(edge: dict[str, Any], verifier_node_id: str) -> bool:
    if edge.get("from_node_id") != verifier_node_id:
        return False
    if edge.get("from_port") != "verification_report":
        return False
    return _selector_outcome(edge) == "failed"


def _is_failed_verification_projection(edge: EdgeProjection, verifier_node_id: str) -> bool:
    if edge.from_node_id != verifier_node_id or edge.from_port != "verification_report":
        return False
    selector = edge.accepted_record_selector
    if not isinstance(selector, dict):
        return False
    return _selector_outcome({"accepted_record_selector": selector}) == "failed"


def _selector_outcome(edge: dict[str, Any]) -> str | None:
    selector = edge.get("accepted_record_selector")
    if not isinstance(selector, dict):
        return None
    try:
        typed_selector = normalize_record_selector(selector)
    except ValueError:
        return None
    if typed_selector.get("record_type") != "verification_report":
        return None
    outcome = typed_selector.get("outcome")
    return outcome if isinstance(outcome, str) else None


def _required_incoming_ports_by_node(
    ops: list[dict[str, Any]],
    created_node_ids: set[str],
) -> dict[str, set[str]]:
    ports: dict[str, set[str]] = {node_id: set() for node_id in created_node_ids}
    for op in ops:
        if op.get("op") != "create_edge":
            continue
        to_node_id = op.get("to_node_id")
        to_port = op.get("to_port")
        if not isinstance(to_node_id, str) or to_node_id not in created_node_ids:
            continue
        if not isinstance(to_port, str) or op.get("required") is False:
            continue
        if not isinstance(op.get("accepted_record_selector"), dict):
            continue
        ports[to_node_id].add(to_port)
    return ports


def _is_corrective_worker(node_id: str, node: dict[str, Any]) -> bool:
    if node.get("kind") != "worker":
        return False
    role = node.get("role")
    task_region_id = node.get("task_region_id")
    return (
        role == "fixer"
        or "corrective" in node_id
        or (isinstance(task_region_id, str) and "corrective" in task_region_id)
    )


def _has_selector_for_port(op: dict[str, Any], port: str) -> bool:
    selector = op.get("accepted_record_selector")
    if not isinstance(selector, dict):
        return False
    try:
        typed_selector = normalize_record_selector(selector)
    except ValueError:
        return False
    return _selector_accepts_port(typed_selector, port)


def _selector_accepts_port(selector: dict[str, Any], port: str) -> bool:
    record_type = selector.get("record_type")
    if record_type == "any_of":
        raw_selectors = selector.get("selectors")
        if not isinstance(raw_selectors, list):
            return False
        for raw_selector in cast(list[Any], raw_selectors):
            if isinstance(raw_selector, dict) and _selector_accepts_port(
                cast(dict[str, Any], raw_selector),
                port,
            ):
                return True
        return False
    if port == "accepted_file_state":
        return record_type == "file_state"
    if port in {
        "verification_evidence",
        "verification_report",
        "plan_verification_report",
    }:
        return record_type in {"verification_report", "check_result"}
    if port == "outstanding_failures":
        return record_type == "failure_record"
    if port == "region_summary":
        return record_type == "analysis_summary"
    if port.startswith("requirement_"):
        return record_type == "requirement_record"
    return record_type == port


def _port_dicts(raw_ports: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_ports, list):
        return []
    return [
        cast(dict[str, Any], port) for port in cast(list[Any], raw_ports) if isinstance(port, dict)
    ]


def _validate_staleness(
    patch: PatchEnvelope,
    current_position: int,
    events_since_base: list[EventEnvelope],
    ops: list[dict[str, Any]],
) -> PatchValidationResult | None:
    if patch.base_graph_position >= current_position:
        return None

    patch_read_set = set[str]().union(*(op_read_set(op) for op in ops))
    invalidating = [
        event
        for event in events_since_base
        if classify_event(event) == "invalidating"
        and _event_touches_read_set(event, patch_read_set)
    ]
    if not invalidating:
        return None

    return PatchValidationResult(
        accepted=False,
        rejection_reason="stale patch conflicts with invalidating events",
        conflicting_events=invalidating,
        read_set_diff={
            "patch_read_set": sorted(patch_read_set),
            "conflicting_event_ids": [event.event_id for event in invalidating],
        },
    )


def _event_touches_read_set(event: EventEnvelope, read_set: set[str]) -> bool:
    node_id = event.payload.get("node_id")
    if isinstance(node_id, str) and node_id in read_set:
        return True

    record_id = event.payload.get("record_id")
    if isinstance(record_id, str) and record_id in read_set:
        return True

    region_node_ids = event.payload.get("region_node_ids")
    return bool(_string_values_from_iterable(region_node_ids) & read_set)


def _op_resource_claim_dicts(op: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect every resource-claim dict a patch op could introduce.

    Claims arrive either directly on ``set_resource_claims`` ops, or nested inside a
    node payload's ``authority.resource_claims`` on node-creation ops (``create_node``,
    ``create_gate``, ``create_appeal`` via ``node``; ``create_revision_attempt`` via
    ``worker_node``/``verifier_node``).
    """
    claims = list(resource_claim_dicts(op.get("resource_claims")))
    for node_key in ("node", "worker_node", "verifier_node"):
        node = op.get(node_key)
        if not isinstance(node, dict):
            continue
        authority = cast(dict[str, Any], node).get("authority")
        if isinstance(authority, dict):
            claims.extend(
                resource_claim_dicts(cast(dict[str, Any], authority).get("resource_claims"))
            )
    return claims


def _is_repo_relative_claim_path(path: str) -> bool:
    if path == "":
        return False
    if path.startswith("/"):
        return False
    normalized = posixpath.normpath(path)
    return normalized != ".." and not normalized.startswith("../")


def _resource_claim_shape_error(claim: dict[str, Any]) -> str | None:
    """Reject claim shapes normalization cannot make sense of.

    Path-in-scope claims (``scope`` set to a repo-relative path instead of the
    canonical ``"repo"``) are intentionally NOT rejected here: they are accepted and
    normalized to ``scope="repo"`` with the path folded into ``paths`` when the event is
    applied (see ``_claim_from_dict`` in commands.py). Only shapes that normalization
    cannot safely interpret — unknown modes, wrong-typed fields, or scope/paths values
    that escape the repo (absolute paths, ``..`` segments) — are rejected here, with a
    message that spells out the canonical shape for the planner.
    """
    mode = claim.get("mode")
    if not isinstance(mode, str) or mode not in RESOURCE_CLAIM_MODES:
        return (
            f"resource_claims mode must be one of {sorted(RESOURCE_CLAIM_MODES)}; got mode={mode!r}"
        )
    scope = claim.get("scope")
    if scope is not None and not isinstance(scope, str):
        return f"resource_claims scope must be a string; got scope={scope!r}"
    raw_paths = claim.get("paths")
    if raw_paths is not None:
        if not isinstance(raw_paths, list) or not all(
            isinstance(path, str) for path in cast(list[Any], raw_paths)
        ):
            return f"resource_claims paths must be a list of strings; got paths={raw_paths!r}"
    if (
        mode in {"read", "write"}
        and isinstance(scope, str)
        and scope not in ("repo", "")
        and not _is_repo_relative_claim_path(scope)
    ):
        return (
            'resource_claims must use scope="repo" with paths=[...]; '
            f"got scope={scope!r} — path prefixes belong in paths, not scope, and must "
            'be repo-relative (no leading "/" and no ".." segments)'
        )
    if isinstance(raw_paths, list):
        for path in cast(list[str], raw_paths):
            # Empty-string path entries are deliberately rejected here in favor of the
            # canonical whole-repo spellings (paths=["."], empty paths, or scope="").
            if not _is_repo_relative_claim_path(path):
                return (
                    "resource_claims paths entries must be repo-relative paths "
                    f'(no leading "/" and no ".." segments): {path!r}'
                )
    return None


def _resource_claim_escalation_reason(
    op: dict[str, Any],
    projection: GraphProjection,
) -> str | None:
    node_id = op.get("node_id")
    if not isinstance(node_id, str):
        return None

    existing_rank = _existing_resource_claim_rank(projection, node_id)
    if existing_rank is None:
        return None

    for claim in resource_claim_dicts(op.get("resource_claims")):
        mode = claim.get("mode")
        requested_rank = MODE_RANK.get(mode) if isinstance(mode, str) else None
        if requested_rank is not None and requested_rank > existing_rank:
            return f"resource claim escalation for {node_id}: {mode}"
    return None


def _existing_resource_claim_rank(projection: GraphProjection, node_id: str) -> int | None:
    ranks = [
        rank
        for claim in resource_claim_dicts(resource_claims_for_node(projection, node_id))
        if isinstance(claim.get("mode"), str)
        for rank in [MODE_RANK.get(claim["mode"])]
        if rank is not None
    ]
    return max(ranks) if ranks else None


def resource_claim_dicts(raw_claims: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_claims, Sequence):
        return []

    claims: list[dict[str, Any]] = []
    for claim in cast(Sequence[Any], raw_claims):
        if isinstance(claim, dict):
            claims.append(cast(dict[str, Any], claim))
        else:
            model_dump = getattr(claim, "model_dump", None)
            if not callable(model_dump):
                continue
            dumped = model_dump()
            if isinstance(dumped, dict):
                claims.append(cast(dict[str, Any], dumped))
    return claims


def _op_to_dict(op: Any) -> dict[str, Any]:
    if isinstance(op, dict):
        return cast(dict[str, Any], op)
    dumped = op.model_dump()
    return cast(dict[str, Any], dumped)


def _string_values(*values: Any) -> set[str]:
    return {value for value in values if isinstance(value, str)}


def _string_values_from_iterable(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {item for item in cast(list[Any], value) if isinstance(item, str)}
