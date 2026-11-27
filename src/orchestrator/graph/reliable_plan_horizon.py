"""Controller-owned reliable-plan horizon construction.

This module owns the semantic expansion of an initial discovery region and
each successor implementation horizon.  The macro boundary supplies the
canonical low-level operation builders and retains later correction and
finalization construction families as explicit collaborators.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, cast

from orchestrator.graph.command_bindings import (
    CheckCommandBindingError,
    has_dynamic_feature_context,
    validate_check_command_binding,
)
from orchestrator.graph.decisions import resolve_decision_applicability
from orchestrator.graph.decision_contracts import CheckChoice
from orchestrator.graph.decision_support import (
    required_batch_commands_view,
    validate_required_batch_checks,
)
from orchestrator.graph.reliable_plan_successor import create_decision_successor_ops
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    input_bindings_for_node_view,
    node_payload_view,
    routine_snapshot_dynamic_feature_view,
)


@dataclass(frozen=True)
class ReliablePlanHorizonPrimitives:
    """Canonical operation builders used by horizon construction.

    Macro expansion remains the planner-facing transport boundary.  Keeping
    these real, typed collaborators explicit lets horizon construction reuse
    the existing operation definitions without coupling this semantic owner to
    macro invocation parsing or to later correction/finalization slices.
    """

    required_str: Callable[[dict[str, Any], str], str]
    reliable_error: Callable[..., ValueError]
    check_binding_error: Callable[..., ValueError]
    operation_token: Callable[[str, str, str, str], str]
    resolve_requirement_bindings: Callable[..., list[tuple[str, str]]]
    implementation_plan_schema: Callable[..., tuple[str, int]]
    create_discovery_region: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_plan_verification: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_successor_planner: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_gap_planner: Callable[[dict[str, Any]], list[dict[str, Any]]]
    create_effectful_batch: Callable[[dict[str, Any]], list[dict[str, Any]]]
    construct_batch_correction: Callable[..., list[dict[str, Any]]]
    accepted_plan_and_verifier: Callable[..., tuple[Any, str]]
    declared_batch_ids_from_plan: Callable[[Any], list[str]]
    batch_verifier_ids: Callable[[GraphProjection], dict[str, str]]
    bind_dependency_verifications: Callable[..., None]
    finalization_ops: Callable[..., list[dict[str, Any]]]
    stamp_semantic_decisions: Callable[..., None]
    bind_exact_requirements: Callable[..., None]


def compile_reliable_plan_horizon_ops(
    args: dict[str, Any],
    *,
    projection: GraphProjection,
    proposed_by_node_id: str,
    patch_id: str,
    primitives: ReliablePlanHorizonPrimitives,
    trusted_plan_record_id: str | None = None,
    trusted_plan_verification_record_id: str | None = None,
    trusted_requirement_record_ids: tuple[str, ...] | None = None,
    implementation_notes: str | None = None,
    next_scope: str | None = None,
    next_requirement_ids: list[str] | None = None,
    trusted_next_requirement_record_ids: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Compile one complete authorized reliable-plan horizon.

    The proposer selects semantic work while the controller fixes generated
    identities, authoritative evidence bindings, snapshots, and continuation
    topology.  It returns operations only after all dependencies resolve.
    """
    parent = node_payload_view(projection, proposed_by_node_id) or {}
    if not isinstance(parent.get("reliable_plan_skeleton_id"), str):
        raise primitives.reliable_error(
            "reliable_plan_planner_required",
            "The caller is not an authorized reliable-plan planner.",
            "construct_reliable_plan_region requires a reliable-plan planner",
        )
    decision_parent = False
    if "routine_snapshot" in input_bindings_for_node_view(projection, proposed_by_node_id):
        decision_parent = (
            resolve_decision_applicability(projection, proposed_by_node_id) is not None
        )
    operation_key = primitives.required_str(args, "operation_key")
    scope = primitives.required_str(args, "scope")
    objective = primitives.required_str(args, "objective")
    acceptance = cast(list[str], args["acceptance"])
    rubric = cast(list[str], args["rubric"])
    dependencies = list(dict.fromkeys(cast(list[str], args.get("dependencies", []))))
    requirement_ids = list(dict.fromkeys(cast(list[str], args["requirement_ids"])))
    requirement_bindings = primitives.resolve_requirement_bindings(
        projection,
        requirement_ids,
        trusted_record_ids=trusted_requirement_record_ids,
    )
    token = primitives.operation_token(
        parent["reliable_plan_skeleton_id"], proposed_by_node_id, operation_key, patch_id
    )
    check_decisions = cast(list[dict[str, Any]], args["checks"])
    if has_dynamic_feature_context([], projection=projection):
        for check_index, check in enumerate(check_decisions):
            check_node = {"node_id": check.get("name") or operation_key, "kind": "check", **check}
            try:
                validate_check_command_binding(check_node, [], projection=projection)
            except CheckCommandBindingError as exc:
                field = "command_definition" if "command_definition" in check else "command_binding"
                raise primitives.check_binding_error(
                    str(exc),
                    code=exc.code,
                    message=exc.safe_message,
                    path=f"macro_invocations[].args.checks[{check_index}].{field}",
                ) from exc
    required_commands = required_batch_commands_view(projection)
    if scope in required_commands and (
        parent.get("role") == "gap_planner" or parent.get("semantic_stage") == "successor_planning"
    ):
        dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
        hidden_oracle_command = dynamic.get("hidden_oracle_command")
        validate_required_batch_checks(
            scope,
            [CheckChoice.model_validate(check) for check in check_decisions],
            required_batch_commands=required_commands,
            hidden_oracle_command=(
                hidden_oracle_command if isinstance(hidden_oracle_command, str) else None
            ),
        )
    checks = [
        {
            "check_id": f"check-{token}-{index}",
            **{
                key: value
                for key, value in check.items()
                if key in {"command_binding", "command_definition"}
            },
        }
        for index, check in enumerate(check_decisions, start=1)
    ]
    requirement_sources = [producer for _record_id, producer in requirement_bindings]

    if parent.get("role") == "gap_planner":
        if not check_decisions:
            raise ValueError("corrective reliable-plan construction requires at least one check")
        return primitives.construct_batch_correction(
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
            requirement_bindings=requirement_bindings,
        )

    if parent.get("semantic_stage") != "successor_planning":
        if dependencies:
            raise primitives.reliable_error(
                "initial_dependencies_forbidden",
                "Initial reliable-plan construction cannot declare dependencies.",
                "initial reliable-plan construction cannot declare batch dependencies",
            )
        schema_id, schema_version = primitives.implementation_plan_schema(
            projection, decision_v1=decision_parent
        )
        discovery_id = f"worker-discovery-{token}"
        verifier_id = f"verifier-plan-{token}"
        successor_id = f"planner-successor-{token}"
        common = {
            "semantic_schema_id": schema_id,
            "semantic_schema_version": schema_version,
            "scope": scope,
            "objective": objective,
            "acceptance": acceptance,
            "requirement_source_node_ids": requirement_sources,
        }
        successor_ops = (
            []
            if decision_parent
            else primitives.create_successor_planner(
                {
                    "region_id": f"successor-{token}",
                    "node_id": successor_id,
                    "evidence_source_node_id": verifier_id,
                    "evidence_source_port": "verification_report",
                    "planning_horizon": 1,
                }
            )
        )
        ops = [
            *primitives.create_discovery_region(
                {**common, "region_id": f"discovery-{token}", "worker_id": discovery_id}
            ),
            *primitives.create_plan_verification(
                {
                    **common,
                    "region_id": f"plan-verification-{token}",
                    "verifier_id": verifier_id,
                    "artifact_source_node_id": discovery_id,
                    "rubric": rubric,
                }
            ),
            *successor_ops,
            *primitives.create_gap_planner(
                {
                    "region_id": f"recovery-plan-{token}",
                    "node_id": f"planner-gap-plan-{token}",
                    "evidence_source_node_id": verifier_id,
                    "evidence_source_port": "verification_report",
                }
            ),
        ]
        if decision_parent:
            discovery_node = next(
                cast(dict[str, Any], operation["node"])
                for operation in ops
                if operation.get("op") == "create_node"
                and cast(dict[str, Any], operation.get("node", {})).get("node_id") == discovery_id
            )
            discovery_node["decision_successor_node_id"] = successor_id
            for operation in ops:
                raw_node = operation.get("node")
                if (
                    operation.get("op") == "create_node"
                    and isinstance(raw_node, dict)
                    and cast(dict[str, Any], raw_node).get("role") == "gap_planner"
                ):
                    cast(dict[str, Any], raw_node)["planning_horizon"] = 1
        primitives.stamp_semantic_decisions(
            ops,
            scope=scope,
            objective=objective,
            requirement_ids=requirement_ids,
            dependencies=dependencies,
            acceptance=acceptance,
            checks=check_decisions,
            rubric=rubric,
            operation_key=operation_key,
        )
        primitives.bind_exact_requirements(ops, requirement_bindings)
        return ops

    horizon = parent.get("planning_horizon")
    remaining = parent.get("reliable_plan_remaining_horizons")
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 1:
        raise ValueError("reliable-plan successor is missing controller-owned planning horizon")
    if not isinstance(remaining, int) or isinstance(remaining, bool) or remaining < 1:
        raise ValueError("reliable-plan successor has no remaining horizon authority")
    if not check_decisions:
        raise ValueError("effectful reliable-plan construction requires at least one check")

    plan_record, plan_verifier_id = primitives.accepted_plan_and_verifier(
        projection,
        scope,
        trusted_plan_record_id=trusted_plan_record_id,
        trusted_verification_record_id=trusted_plan_verification_record_id,
        bound_node_id=proposed_by_node_id,
    )
    declared_batch_ids = primitives.declared_batch_ids_from_plan(plan_record)
    unknown_dependencies = sorted(set(dependencies) - set(declared_batch_ids))
    if unknown_dependencies:
        raise primitives.reliable_error(
            "dependency_not_declared",
            "Dependencies must reference batches declared by the accepted plan.",
            "reliable-plan dependencies include undeclared batches",
            path="macro_invocations[].args.dependencies",
        )
    if scope in dependencies:
        raise primitives.reliable_error(
            "dependency_self_reference",
            "The current reliable-plan batch cannot depend on itself.",
            "reliable-plan batch contains a self dependency",
            path="macro_invocations[].args.dependencies",
        )
    existing_batch_verifiers = primitives.batch_verifier_ids(projection)
    unresolved_dependencies = sorted(set(dependencies) - set(existing_batch_verifiers))
    if unresolved_dependencies:
        raise primitives.reliable_error(
            "dependency_not_materialized",
            "Dependencies must reference previously materialized accepted batches.",
            "reliable-plan dependencies include batches that are not yet materialized",
            path="macro_invocations[].args.dependencies",
        )

    schema_id = plan_record.value.schema_id
    schema_version = plan_record.value.schema_version
    worker_id = f"worker-batch-{token}"
    verifier_id = f"verifier-batch-{token}"
    parent_region_id = parent.get("task_region_id")
    if not isinstance(parent_region_id, str) or not parent_region_id:
        raise ValueError("reliable-plan successor is missing controller-owned task region")
    region_id = parent_region_id
    ops = primitives.create_effectful_batch(
        {
            "region_id": region_id,
            "batch_id": scope,
            "plan_source_node_id": plan_record.producer_node_id,
            "plan_verification_source_node_id": plan_verifier_id,
            "semantic_schema_id": schema_id,
            "semantic_schema_version": schema_version,
            "objective": objective,
            "acceptance": acceptance,
            "checks": checks,
            "rubric": rubric,
            "planning_horizon": horizon,
            "requirement_source_node_ids": requirement_sources,
            "worker_id": worker_id,
            "verifier_id": verifier_id,
            "implementation_notes": implementation_notes,
        }
    )
    primitives.bind_dependency_verifications(
        ops,
        worker_id=worker_id,
        dependencies=dependencies,
        verifier_ids=existing_batch_verifiers,
    )
    successor_id: str | None = None
    successor_requirement_bindings: list[tuple[str, str]] = []
    if remaining > 1:
        successor_requirement_bindings = requirement_bindings
        successor_scope = scope
        if decision_parent:
            if (
                next_scope is None
                or next_requirement_ids is None
                or trusted_next_requirement_record_ids is None
            ):
                raise ValueError(
                    "decision successor requires exact next-batch scope and requirements"
                )
            successor_scope = next_scope
            successor_requirement_bindings = primitives.resolve_requirement_bindings(
                projection,
                next_requirement_ids,
                trusted_record_ids=trusted_next_requirement_record_ids,
            )
        successor_requirement_sources = [
            producer for _record_id, producer in successor_requirement_bindings
        ]
        successor_id = f"planner-successor-{token}"
        if decision_parent:
            ops.extend(
                create_decision_successor_ops(
                    projection=projection,
                    plan_record=plan_record,
                    plan_verifier_node_id=plan_verifier_id,
                    region_id=f"successor-{token}",
                    node_id=successor_id,
                    evidence_source_node_id=verifier_id,
                    planning_horizon=horizon + 1,
                    create_successor_planner=primitives.create_successor_planner,
                    scope=successor_scope,
                    requirement_ids=next_requirement_ids,
                    trusted_requirement_record_ids=trusted_next_requirement_record_ids,
                )
            )
        else:
            ops.extend(
                primitives.create_successor_planner(
                    {
                        "region_id": f"successor-{token}",
                        "node_id": successor_id,
                        "evidence_source_node_id": verifier_id,
                        "evidence_source_port": "verification_report",
                        "planning_horizon": horizon + 1,
                        "scope": successor_scope,
                        "requirement_source_node_ids": successor_requirement_sources,
                    }
                )
            )
        ops.extend(
            primitives.create_gap_planner(
                {
                    "region_id": f"recovery-{token}",
                    "node_id": f"planner-gap-batch-{token}",
                    "evidence_source_node_id": verifier_id,
                    "evidence_source_port": "verification_report",
                }
            )
        )
    else:
        batch_verifiers = {**existing_batch_verifiers, scope: verifier_id}
        missing_batches = sorted(set(declared_batch_ids) - set(batch_verifiers))
        if missing_batches:
            raise ValueError(
                "final reliable-plan region is missing prior batch verifiers: "
                + ", ".join(missing_batches)
            )
        ops.extend(
            primitives.finalization_ops(
                token=token,
                region_id=region_id,
                declared_batch_ids=declared_batch_ids,
                batch_verifiers=batch_verifiers,
                rubric=rubric,
                acceptance=acceptance,
            )
        )
        final_acceptance_id = f"check-final-acceptance-{token}"
        final_audit_id = f"verifier-final-audit-{token}"
        for label, source_id, source_port in (
            ("batch", verifier_id, "verification_report"),
            ("acceptance", final_acceptance_id, "check_result"),
            ("audit", final_audit_id, "verification_report"),
        ):
            ops.extend(
                primitives.create_gap_planner(
                    {
                        "region_id": f"recovery-{label}-{token}",
                        "node_id": f"planner-gap-{label}-{token}",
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
        dependencies=dependencies,
        acceptance=acceptance,
        checks=check_decisions,
        rubric=rubric,
        operation_key=operation_key,
    )
    primitives.bind_exact_requirements(ops, requirement_bindings)
    if remaining > 1 and decision_parent:
        assert successor_id is not None
        primitives.bind_exact_requirements(
            ops,
            successor_requirement_bindings,
            target_node_ids={successor_id},
        )
    return ops
