"""Pure reliable-plan semantic policy for graph patch validation.

Construction helpers may produce these shapes, but this module validates
untrusted submitted patches independently at the controller boundary.
"""

from collections.abc import Mapping, Sequence
from typing import Any, cast

from orchestrator.graph.contracts import binding_policy, merge_bound_record_ids
from orchestrator.graph.batch_decision import resolve_batch_decision_context
from orchestrator.graph.correction_decision import resolve_correction_decision_context
from orchestrator.graph.decision_support import (
    DecisionContractResolutionError,
    resolve_decision_applicability,
    verified_amendment_rework_failure,
)
from orchestrator.graph.models import (
    PatchEnvelope,
    SemanticArtifactRecord,
    VerificationReportRecord,
    record_selector_matches,
)
from orchestrator.graph.projection_queries import (
    edges_view,
    effective_active_node_ids_view,
    input_bindings_for_node_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    record_payloads_view,
    output_record_payloads_view,
    output_records_by_node_port_view,
    reliable_plan_successor_horizon_materialized,
    routine_snapshot_dynamic_feature_view,
    semantic_schema_declarations_view,
)
from orchestrator.graph.projections import GraphProjection
from orchestrator.graph.semantic_applicability import (
    accepted_declared_batch_ids,
    accepted_implementation_plan_records,
    effective_implementation_plan_records,
    implementation_plan_authority_errors,
    classify_write_worker_semantics,
)
from orchestrator.graph.semantic_artifacts import (
    accepted_semantic_declaration,
    declared_plan_batch_ids,
    semantic_artifact_content,
    validate_semantic_artifact_content,
)


def validate_semantic_stage_invariants(
    ops: list[dict[str, Any]],
    projection: GraphProjection,
    actor_role: str,
    *,
    proposed_by_node_id: str,
) -> str | None:
    """Enforce reliable-plan semantics on staged nodes, not merely prompts."""
    created = _created_nodes_by_id(ops)
    edge_ops = [op for op in ops if op.get("op") == "create_edge"]
    authority_errors = implementation_plan_authority_errors(projection)
    if authority_errors:
        return "selected implementation plan authority is invalid: " + next(
            iter(authority_errors.values())
        )
    declared_batches = accepted_declared_batch_ids(projection)
    known_payloads = {
        node_id: payload
        for node_id in node_kinds_view(projection)
        if (payload := node_payload_view(projection, node_id)) is not None
    }
    retired_node_ids = {
        cast(str, op["node_id"])
        for op in ops
        if op.get("op") == "retire_node" and isinstance(op.get("node_id"), str)
    }
    active_existing_ids = set(
        effective_active_node_ids_view(
            projection,
            additionally_retired_node_ids=tuple(sorted(retired_node_ids)),
        )
    )
    active_node_ids = active_existing_ids | set(created)
    known_payloads = {
        node_id: payload
        for node_id, payload in known_payloads.items()
        if node_id in active_existing_ids
    }
    all_payloads = {**known_payloads, **created}
    all_edges = [
        edge.model_dump(mode="json")
        for edge in edges_view(projection).values()
        if edge.from_node_id in active_node_ids and edge.to_node_id in active_node_ids
    ]
    all_edges.extend(
        edge
        for edge in edge_ops
        if edge.get("from_node_id") in active_node_ids and edge.get("to_node_id") in active_node_ids
    )
    declarations = semantic_schema_declarations_view(projection)

    existing_batch_regions: dict[str, str] = {}
    for payload in known_payloads.values():
        batch_id = payload.get("declared_batch_id")
        region_id = payload.get("task_region_id")
        if isinstance(batch_id, str) and isinstance(region_id, str):
            existing_batch_regions.setdefault(batch_id, region_id)

    region_batches: dict[str, set[str]] = {}
    for payload in all_payloads.values():
        if payload.get("semantic_stage") != "effectful_batch":
            continue
        batch_id = payload.get("declared_batch_id")
        region_id = payload.get("task_region_id")
        if isinstance(batch_id, str) and isinstance(region_id, str):
            region_batches.setdefault(region_id, set()).add(batch_id)
    collapsed = next(
        ((region_id, batches) for region_id, batches in region_batches.items() if len(batches) > 1),
        None,
    )
    if collapsed is not None:
        return (
            f"declared batches must use distinct task regions: {collapsed[0]} contains "
            + ", ".join(sorted(collapsed[1]))
        )

    for node_id, node in created.items():
        kind = node.get("kind")
        stage = node.get("semantic_stage")
        write_applicability = classify_write_worker_semantics(
            node_id,
            node,
            projection,
            # A newly created correction cites immutable records through
            # patch-local edges even when their producer nodes are retired in
            # this same replacement.  Active-topology filtering must not erase
            # that historical provenance while classifying the new worker.
            edges=edge_ops,
            nodes=created,
        )
        if stage == "discovery":
            if kind != "worker" or node.get("role") != "discovery":
                return "semantic discovery stage must be a discovery worker"
            if node.get("access_mode") != "read_only":
                return "semantic discovery stage must be read_only"
            if not _declares_semantic_artifact_output(node):
                return "semantic discovery stage must declare a semantic_artifact output"
            schema_id = node.get("semantic_schema_id")
            schema_version = node.get("semantic_schema_version")
            if (
                not isinstance(schema_id, str)
                or not isinstance(schema_version, int)
                or (accepted_semantic_declaration(declarations, schema_id, schema_version) is None)
            ):
                return "semantic discovery stage requires an accepted exact schema declaration"

        if stage == "plan_verification":
            if kind != "verifier":
                return "plan verification stage must be an independent verifier"
            incoming = [edge for edge in all_edges if edge.get("to_node_id") == node_id]
            semantic_edges = [
                edge for edge in incoming if edge.get("to_port") == "semantic_artifact"
            ]
            if len(semantic_edges) != 1:
                return "plan verification requires exactly one declared semantic artifact input"
            if semantic_edges[0].get("from_node_id") == node_id:
                return "plan verification must be independent from artifact production"
            if not any(
                str(edge.get("to_port", "")).startswith("requirement_") for edge in incoming
            ):
                return "plan verification requires bound requirement evidence"
            schema_id = node.get("semantic_schema_id")
            schema_version = node.get("semantic_schema_version")
            if (
                not isinstance(schema_id, str)
                or not isinstance(schema_version, int)
                or (accepted_semantic_declaration(declarations, schema_id, schema_version) is None)
            ):
                return "plan verification requires an accepted exact schema declaration"

        if (
            actor_role != "human"
            and kind == "worker"
            and stage == "corrective_work"
            and write_applicability not in {"semantic_plan_revision", "declared_batch_correction"}
        ):
            correction_error = _corrective_evidence_error(
                node_id,
                node,
                edge_ops,
                projection,
                proposed_by_node_id=proposed_by_node_id,
            )
            if correction_error is not None:
                return correction_error

        if (
            kind == "worker"
            and stage == "corrective_work"
            and write_applicability == "semantic_plan_revision"
            and not _declares_required_semantic_artifact_output(node)
        ):
            return "semantic plan revision must declare a required semantic_artifact output"

        if kind == "worker" and node.get("access_mode") == "write" and declared_batches:
            if write_applicability == "invalid_declared_batch_write":
                return "implementation against a declared batch plan must use effectful_batch semantics"

        if stage == "effectful_batch" and kind == "worker":
            batch_id = node.get("declared_batch_id")
            region_id = node.get("task_region_id")
            amendment = node.get("accepted_plan_amendment_record_id")
            if not isinstance(batch_id, str) or not isinstance(region_id, str):
                return "effectful batch requires declared_batch_id and distinct task_region_id"
            if declared_batches and batch_id not in declared_batches:
                amendment_error = _plan_amendment_error(projection, amendment, batch_id)
                if amendment_error is not None:
                    return amendment_error
            existing_region = existing_batch_regions.get(batch_id)
            if (
                existing_region is not None
                and existing_region != region_id
                and not isinstance(amendment, str)
            ):
                return f"batch {batch_id} is already represented by region {existing_region}"
            error = _effectful_batch_shape_error(
                node_id,
                batch_id,
                region_id,
                all_edges,
                all_payloads,
            )
            if error is not None:
                return error

    if declared_batches:
        final_gates = {
            node_id: node
            for node_id, node in all_payloads.items()
            if node.get("kind") == "final_gate" and node_id not in retired_node_ids
        }
        for node_id, node in final_gates.items():
            error = _final_gate_semantic_error(
                node_id, node, all_edges, all_payloads, declared_batches
            )
            if error is not None:
                return error
    return None


def _finalization_plan_order_error(
    projection: GraphProjection,
    proposed_by_node_id: str,
    created: dict[str, dict[str, Any]],
    ops: list[dict[str, Any]],
) -> str | None:
    """Bind every final obligation to the selected plan's ordered batches."""
    batch_targets: set[str] = set()
    for op in ops:
        if op.get("op") != "create_edge":
            continue
        target, source, port = op.get("to_node_id"), op.get("from_node_id"), op.get("to_port")
        source_node = (
            created.get(source) or node_payload_view(projection, source) or {}
            if isinstance(source, str) and source != "*"
            else {}
        )
        if isinstance(target, str) and (
            (isinstance(port, str) and port.startswith("verification_report_batch_"))
            or (
                op.get("from_port") == "verification_report"
                and (
                    (
                        source_node.get("kind") == "verifier"
                        and source_node.get("semantic_stage")
                        in {"effectful_batch", "corrective_work"}
                    )
                    or (source == "*" and op.get("from_node_kind") == "verifier")
                )
            )
        ):
            batch_targets.add(target)

    def is_final_node(node: dict[str, Any]) -> bool:
        return node.get("semantic_stage") in {"final_acceptance", "final_audit", "final_gate"} or (
            node.get("kind") == "final_gate"
        )

    final_nodes = {node_id: node for node_id, node in created.items() if is_final_node(node)}
    for node_id in batch_targets - set(created):
        node = node_payload_view(projection, node_id)
        if node is not None and is_final_node(node):
            final_nodes[node_id] = node
    if not final_nodes:
        return None
    plans = effective_implementation_plan_records(projection)
    binding = input_bindings_for_node_view(projection, proposed_by_node_id).get("semantic_artifact")
    selected_plan: SemanticArtifactRecord | None = None
    if binding is not None:
        records = output_record_payloads_view(projection)
        bound_artifacts = [records.get(record_id) for record_id in binding.record_ids]
        if not bound_artifacts or any(
            not isinstance(record, SemanticArtifactRecord) for record in bound_artifacts
        ):
            return "finalization requires one exact bound accepted implementation plan"
        bound_plans = [
            record
            for record in bound_artifacts
            if isinstance(record, SemanticArtifactRecord)
            and record.value.semantic_role == "implementation_plan"
        ]
        if bound_plans:
            if len(bound_artifacts) != 1 or bound_plans[0].record_id not in plans:
                return "finalization requires one exact bound accepted implementation plan"
            selected_plan = plans[bound_plans[0].record_id]

    batch_orders: dict[str, tuple[str, ...]] = {}
    for record_id, plan in plans.items():
        try:
            batch_ids = declared_plan_batch_ids(plan)
        except ValueError:
            content = semantic_artifact_content(plan)
            if (
                selected_plan is not None
                and record_id == selected_plan.record_id
                and (content is not None and "batches" in content)
            ):
                return "finalization requires an accepted plan with ordered batches"
            continue
        if batch_ids:
            batch_orders[record_id] = tuple(batch_ids)
    if not batch_orders:
        return None
    if selected_plan is not None and selected_plan.record_id not in batch_orders:
        # A selected non-batch plan can own an independent final check even
        # when another plan declares batches. Still enforce the batch contract
        # on any final node that actually declares or consumes batch evidence.
        def declares_batch_evidence(node: dict[str, Any]) -> bool:
            inputs = node.get("inputs")
            if not isinstance(inputs, list):
                return False
            for item in cast(list[Any], inputs):
                if isinstance(item, dict):
                    port = cast(dict[str, Any], item).get("port")
                    if isinstance(port, str) and port.startswith("verification_report_batch_"):
                        return True
            return False

        final_nodes = {
            node_id: node
            for node_id, node in final_nodes.items()
            if "declared_batch_ids" in node
            or node_id in batch_targets
            or declares_batch_evidence(node)
        }
        if not final_nodes:
            return None
    if selected_plan is not None and selected_plan.record_id in batch_orders:
        orders = {batch_orders[selected_plan.record_id]}
    else:
        scopes = {
            batch_id
            for node in created.values()
            if node.get("kind") == "worker"
            and node.get("semantic_stage") in {"effectful_batch", "corrective_work"}
            and isinstance(batch_id := node.get("declared_batch_id"), str)
        }
        orders = {order for order in batch_orders.values() if not scopes or scopes.issubset(order)}
    if len(orders) != 1:
        return "finalization requires an unambiguous accepted plan batch order"
    expected_order = list(next(iter(orders)))
    for node_id, node in final_nodes.items():
        if node.get("declared_batch_ids") != expected_order:
            return f"final node {node_id} declared_batch_ids order must match the accepted plan"
    return None


def validate_reliable_plan_topology(
    patch: PatchEnvelope,
    ops: list[dict[str, Any]],
    projection: GraphProjection,
    *,
    edge_facts_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    parent = node_payload_view(projection, patch.proposed_by_node_id) or {}
    skeleton_id = parent.get("reliable_plan_skeleton_id")
    created = _created_nodes_by_id(ops)
    # Any planner or operator can create run-wide obligations against an
    # accepted semantic plan. Their batch order controls which snapshot final
    # acceptance checks, even when the proposer has no sealed plan skeleton.
    final_order_error = _finalization_plan_order_error(
        projection, patch.proposed_by_node_id, created, ops
    )
    if not isinstance(skeleton_id, str) and final_order_error is None:
        return None

    edges = [op for op in ops if op.get("op") == "create_edge"]
    edge_facts = [
        {
            "edge_id": edge.get("edge_id"),
            "source_node_id": edge.get("from_node_id"),
            "source_port": edge.get("from_port"),
            "target_node_id": edge.get("to_node_id"),
            "target_port": edge.get("to_port"),
            **edge_facts_by_id.get(str(edge.get("edge_id")), {}),
        }
        for edge in edges
    ]
    requested_semantic_schemas = {
        f"{node.get('semantic_schema_id')}@{node.get('semantic_schema_version')}"
        for node in created.values()
        if isinstance(node.get("semantic_schema_id"), str)
        and isinstance(node.get("semantic_schema_version"), int)
    }
    accepted_semantic_schemas = {
        f"{schema_id}@{version}"
        for schema_id, version in semantic_schema_declarations_view(projection)
    }
    single_edge = edge_facts[0] if len(edge_facts) == 1 else {}
    diagnostics: dict[str, Any] = {
        "patch_id": patch.patch_id,
        "invariant": "reliable_plan_verified_topology",
        "proposed_by_node_id": patch.proposed_by_node_id,
        "reliable_plan_skeleton_id": skeleton_id,
        "created_node_ids": sorted(created),
        "source_node_id": single_edge.get("source_node_id"),
        "source_port": single_edge.get("source_port"),
        "target_node_id": single_edge.get("target_node_id"),
        "target_port": single_edge.get("target_port"),
        "edge_facts": edge_facts,
        "requested_schemas": sorted(requested_semantic_schemas),
        "declared_schemas": sorted(accepted_semantic_schemas),
        "accepted_schemas": sorted(requested_semantic_schemas & accepted_semantic_schemas),
        "missing_schemas": sorted(requested_semantic_schemas - accepted_semantic_schemas),
        "incompatible_schemas": [],
    }

    if final_order_error is not None:
        return (
            f"patch {patch.patch_id} {final_order_error}",
            {**diagnostics, "violation": "invalid_finalization_batch_order"},
        )

    successor_authority_error = _decision_successor_authority_error(
        projection, patch.proposed_by_node_id, created, edges
    )
    if successor_authority_error is not None:
        return (
            f"patch {patch.patch_id} {successor_authority_error}",
            {**diagnostics, "violation": "invalid_decision_successor_authority"},
        )

    if (
        parent.get("semantic_stage") == "successor_planning"
        and verified_amendment_rework_failure(projection, patch.proposed_by_node_id) is None
        and not (
            reliable_plan_successor_horizon_materialized(projection, patch.proposed_by_node_id)
        )
    ):
        human_gates = {
            node_id: node for node_id, node in created.items() if node.get("kind") == "human_gate"
        }
        amendment_successors = {
            node_id: node
            for node_id, node in created.items()
            if node.get("kind") == "planner"
            and node.get("role") == "planner"
            and node.get("semantic_stage") == "successor_planning"
            and isinstance(node.get("accepted_plan_amendment_record_id"), str)
        }
        if human_gates:
            if len(human_gates) != 1 or len(created) != 1:
                return (
                    f"patch {patch.patch_id} reliable-plan blocker must create exactly one "
                    "human decision request",
                    {**diagnostics, "violation": "invalid_successor_blocker"},
                )
            gate = next(iter(human_gates.values()))
            request = gate.get("decision_request")
            if (
                not isinstance(request, dict)
                or cast(dict[str, Any], request).get("decision_type") != "clarification"
                or cast(dict[str, Any], request).get("target_node_id") != patch.proposed_by_node_id
            ):
                return (
                    f"patch {patch.patch_id} reliable-plan blocker must target its exact "
                    "successor lineage",
                    {**diagnostics, "violation": "invalid_successor_blocker"},
                )
            return None
        if amendment_successors:
            return _validate_reliable_plan_amendment_topology(
                patch=patch,
                created=created,
                edges=edges,
                projection=projection,
                diagnostics=diagnostics,
            )
        remaining = parent.get("reliable_plan_remaining_horizons")
        horizon_workers = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "worker" and node.get("semantic_stage") == "effectful_batch"
        }
        successor_planners = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "planner"
            and node.get("role") == "planner"
            and node.get("semantic_stage") == "successor_planning"
        }
        final_acceptance_checks = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "check"
            and node.get("semantic_stage") == "final_acceptance"
            and node.get("command_binding") == "dynamic_feature_acceptance"
        }
        final_audits = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "verifier" and node.get("semantic_stage") == "final_audit"
        }
        final_gates = {
            node_id for node_id, node in created.items() if node.get("kind") == "final_gate"
        }
        recovery_planners = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "planner" and node.get("role") == "gap_planner"
        }
        diagnostics.update(
            {
                "horizon_worker_ids": sorted(horizon_workers),
                "successor_planner_ids": sorted(successor_planners),
                "final_acceptance_check_ids": sorted(final_acceptance_checks),
                "final_audit_ids": sorted(final_audits),
                "final_gate_ids": sorted(final_gates),
                "recovery_planner_ids": sorted(recovery_planners),
            }
        )
        if len(horizon_workers) != 1:
            return (
                f"patch {patch.patch_id} reliable-plan horizon must atomically create exactly "
                "one complete effectful batch region",
                {**diagnostics, "violation": "incomplete_reliable_plan_horizon"},
            )
        if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining > 1:
            if (
                len(successor_planners) != 1
                or len(recovery_planners) != 1
                or final_acceptance_checks
                or final_audits
                or final_gates
            ):
                return (
                    f"patch {patch.patch_id} nonfinal reliable-plan horizon must atomically "
                    "create its batch and exactly one successor planner",
                    {**diagnostics, "violation": "incomplete_reliable_plan_horizon"},
                )
        elif remaining == 1:
            if (
                successor_planners
                or len(recovery_planners) != 3
                or len(final_acceptance_checks) != 1
                or len(final_audits) != 1
                or len(final_gates) != 1
            ):
                return (
                    f"patch {patch.patch_id} final reliable-plan horizon must atomically create "
                    "its batch, dynamic acceptance check, final audit, and final gate",
                    {**diagnostics, "violation": "incomplete_reliable_plan_final_horizon"},
                )
        else:
            return (
                f"patch {patch.patch_id} reliable-plan horizon has invalid remaining authority",
                {**diagnostics, "violation": "invalid_successor_horizon"},
            )

    if (
        parent.get("role") == "gap_planner"
        or verified_amendment_rework_failure(projection, patch.proposed_by_node_id) is not None
    ):
        corrective_workers = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "worker" and node.get("semantic_stage") == "corrective_work"
        }
        successor_planners = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "planner"
            and node.get("role") == "planner"
            and node.get("semantic_stage") == "successor_planning"
        }
        final_acceptance_checks = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "check"
            and node.get("semantic_stage") == "final_acceptance"
            and node.get("command_binding") == "dynamic_feature_acceptance"
        }
        final_audits = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "verifier" and node.get("semantic_stage") == "final_audit"
        }
        final_gates = {
            node_id for node_id, node in created.items() if node.get("kind") == "final_gate"
        }
        recovery_planners = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "planner" and node.get("role") == "gap_planner"
        }
        if corrective_workers:
            nonfinal_complete = (
                len(successor_planners) == 1
                and not final_acceptance_checks
                and not final_audits
                and not final_gates
                and len(recovery_planners) == 1
            )
            final_complete = (
                not successor_planners
                and len(final_acceptance_checks) == 1
                and len(final_audits) == 1
                and len(final_gates) == 1
                and len(recovery_planners) == 3
            )
            if len(corrective_workers) != 1 or not (nonfinal_complete or final_complete):
                return (
                    f"patch {patch.patch_id} reliable-plan correction requires exactly one "
                    "corrective worker with complete success and failure continuations",
                    {**diagnostics, "violation": "invalid_reliable_plan_correction"},
                )
            return None

    deferred_successor_id = parent.get("decision_successor_node_id")
    if parent.get("semantic_stage") == "discovery" and isinstance(deferred_successor_id, str):
        if set(created) != {deferred_successor_id}:
            return (
                f"patch {patch.patch_id} decision plan acceptance may materialize only its "
                "deferred first successor",
                {**diagnostics, "violation": "invalid_deferred_plan_successor"},
            )
        successor = created[deferred_successor_id]
        plan_verifier_ids = {
            edge.to_node_id
            for edge in edges_view(projection).values()
            if edge.from_node_id == patch.proposed_by_node_id
            and edge.from_port == "semantic_artifact"
            and edge.to_port == "semantic_artifact"
            and (target := node_payload_view(projection, edge.to_node_id)) is not None
            and target.get("semantic_stage") == "plan_verification"
        }
        if len(plan_verifier_ids) != 1:
            return (
                f"patch {patch.patch_id} deferred successor requires one existing plan verifier",
                {**diagnostics, "violation": "invalid_deferred_plan_verifier"},
            )
        plan_verifier_id = next(iter(plan_verifier_ids))
        required_edges = {
            (edge.get("from_node_id"), edge.get("from_port"), edge.get("to_port"))
            for edge in edges
            if edge.get("to_node_id") == deferred_successor_id and edge.get("required") is not False
        }
        required_triples = {
            (patch.proposed_by_node_id, "semantic_artifact", "semantic_artifact"),
            (plan_verifier_id, "verification_report", "verification_report"),
            (plan_verifier_id, "verification_report", "plan_verification_report"),
        }
        requirement_edges = [
            edge
            for edge in edges
            if edge.get("to_node_id") == deferred_successor_id
            and str(edge.get("to_port", "")).startswith("requirement_")
            and isinstance(edge.get("accepted_record_selector"), dict)
            and isinstance(
                cast(dict[str, Any], edge["accepted_record_selector"]).get("record_id"),
                str,
            )
        ]
        if (
            successor.get("kind") != "planner"
            or successor.get("role") != "planner"
            or successor.get("semantic_stage") != "successor_planning"
            or successor.get("planning_horizon") != 1
            or not isinstance(successor.get("scope"), str)
            or not isinstance(successor.get("reliable_plan_remaining_horizons"), int)
            or not requirement_edges
            or not required_triples.issubset(required_edges)
        ):
            return (
                f"patch {patch.patch_id} deferred successor lacks exact plan and batch authority",
                {**diagnostics, "violation": "invalid_deferred_plan_successor"},
            )
        return None

    if (
        parent.get("reliable_plan_one_horizon_authorized") is True
        and parent.get("semantic_stage") != "successor_planning"
        and parent.get("role") != "gap_planner"
    ):
        discovery_ids = {
            node_id
            for node_id, node in created.items()
            if node.get("semantic_stage") == "discovery"
        }
        verifier_ids = {
            node_id
            for node_id, node in created.items()
            if node.get("semantic_stage") == "plan_verification"
        }
        successor_ids = {
            node_id
            for node_id, node in created.items()
            if node.get("semantic_stage") == "successor_planning"
        }
        recovery_ids = {
            node_id
            for node_id, node in created.items()
            if node.get("kind") == "planner" and node.get("role") == "gap_planner"
        }
        diagnostics.update(
            {
                "discovery_node_ids": sorted(discovery_ids),
                "plan_verifier_node_ids": sorted(verifier_ids),
                "successor_node_ids": sorted(successor_ids),
                "recovery_node_ids": sorted(recovery_ids),
            }
        )
        expected_executable_ids = discovery_ids | verifier_ids | successor_ids | recovery_ids
        dispatchable_ids = {
            node_id
            for node_id, node in created.items()
            if node.get("state", "planned") not in {"completed", "cancelled", "failed", "retired"}
        }
        diagnostics.update(
            {
                "executable_node_ids": sorted(dispatchable_ids),
                "expected_executable_node_ids": sorted(expected_executable_ids),
            }
        )
        if any(node.get("semantic_stage") == "effectful_batch" for node in created.values()):
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton cannot create "
                "effectful work before passed plan verification",
                {**diagnostics, "violation": "preverification_effectful_work"},
            )
        if len(discovery_ids) != 1:
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton requires exactly one "
                "analysis-only discovery node",
                {**diagnostics, "violation": "missing_or_ambiguous_discovery"},
            )
        if len(verifier_ids) != 1:
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton requires exactly one "
                "independent plan verifier",
                {**diagnostics, "violation": "missing_or_ambiguous_plan_verifier"},
            )
        decision_deferred = (
            not successor_ids
            and len(discovery_ids) == 1
            and isinstance(
                created[next(iter(discovery_ids))].get("decision_successor_node_id"), str
            )
        )
        if len(successor_ids) != 1 and not decision_deferred:
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton requires exactly one "
                "successor planner",
                {**diagnostics, "violation": "missing_or_ambiguous_successor"},
            )
        if len(recovery_ids) != 1:
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton requires exactly one "
                "failed-plan recovery planner",
                {**diagnostics, "violation": "missing_or_ambiguous_plan_recovery"},
            )
        if dispatchable_ids != expected_executable_ids:
            return (
                f"patch {patch.patch_id} reliable-plan initial skeleton executable set must "
                "contain only discovery, independent plan verifier, successor, and recovery "
                "planner",
                {
                    **diagnostics,
                    "violation": "unexpected_initial_executable_nodes",
                    "unexpected_executable_node_ids": sorted(
                        dispatchable_ids - expected_executable_ids
                    ),
                },
            )

        discovery_id = next(iter(discovery_ids))
        verifier_id = next(iter(verifier_ids))
        successor_id = (
            cast(str, created[discovery_id]["decision_successor_node_id"])
            if decision_deferred
            else next(iter(successor_ids))
        )
        if not decision_deferred:
            contract_error = _reliable_plan_initial_contract_error(
                discovery_id=discovery_id,
                discovery=created[discovery_id],
                verifier_id=verifier_id,
                verifier=created[verifier_id],
                successor_id=successor_id,
                successor=created[successor_id],
            )
            if contract_error is not None:
                violation, detail = contract_error
                return (
                    f"patch {patch.patch_id} reliable-plan initial skeleton has invalid {detail}",
                    {**diagnostics, "violation": violation, "contract_error": detail},
                )
        discovery_requirement_edges = [
            edge
            for edge in edges
            if edge.get("to_node_id") == discovery_id
            and str(edge.get("to_port", "")).startswith("requirement_")
            and edge.get("required") is not False
        ]
        verifier_requirement_edges = [
            edge
            for edge in edges
            if edge.get("to_node_id") == verifier_id
            and str(edge.get("to_port", "")).startswith("requirement_")
            and edge.get("required") is not False
        ]
        if not discovery_requirement_edges or not verifier_requirement_edges:
            return (
                f"patch {patch.patch_id} reliable-plan discovery and plan verifier must both "
                "bind required requirement evidence",
                {**diagnostics, "violation": "missing_requirement_bindings"},
            )
        if not any(
            edge.get("from_node_id") == discovery_id
            and edge.get("from_port") == "semantic_artifact"
            and edge.get("to_node_id") == verifier_id
            and edge.get("to_port") == "semantic_artifact"
            for edge in edges
        ):
            return (
                f"patch {patch.patch_id} plan verifier must consume the exact discovery "
                "semantic_artifact",
                {**diagnostics, "violation": "unbound_discovery_plan"},
            )
        successor_edges = [
            edge
            for edge in edges
            if edge.get("from_node_id") == verifier_id
            and edge.get("from_port") == "verification_report"
            and edge.get("to_node_id") == successor_id
            and edge.get("to_port") == "verification_report"
        ]
        if not decision_deferred and (
            len(successor_edges) != 1 or _selector_field(successor_edges[0], "outcome") != "passed"
        ):
            return (
                f"patch {patch.patch_id} successor planner must be bound to the independent "
                "plan verifier's passed verification_report",
                {**diagnostics, "violation": "successor_not_pass_gated"},
            )
        recovery_id = next(iter(recovery_ids))
        recovery_edges = [
            edge
            for edge in edges
            if edge.get("from_node_id") == verifier_id
            and edge.get("from_port") == "verification_report"
            and edge.get("to_node_id") == recovery_id
            and edge.get("to_port") == "verification_evidence"
        ]
        recovery_selector = (
            cast(dict[str, Any], recovery_edges[0].get("accepted_record_selector"))
            if len(recovery_edges) == 1
            and isinstance(recovery_edges[0].get("accepted_record_selector"), dict)
            else {}
        )
        recovery_options = recovery_selector.get("selectors")
        typed_recovery_options = (
            cast(list[Any], recovery_options) if isinstance(recovery_options, list) else []
        )
        recovery_is_failed_report = False
        for raw_option in typed_recovery_options:
            if not isinstance(raw_option, dict):
                continue
            option = cast(dict[str, Any], raw_option)
            if (
                option.get("record_type") == "verification_report"
                and option.get("outcome") == "failed"
            ):
                recovery_is_failed_report = True
                break
        if len(recovery_edges) != 1 or not recovery_is_failed_report:
            return (
                f"patch {patch.patch_id} recovery planner must be bound to the independent "
                "plan verifier's failed verification_report",
                {**diagnostics, "violation": "plan_recovery_not_failure_gated"},
            )
        return None

    effectful_ids = {
        node_id
        for node_id, node in created.items()
        if node.get("semantic_stage") == "effectful_batch" and node.get("kind") == "worker"
    }
    if not effectful_ids:
        if parent.get("semantic_stage") == "successor_planning" and any(
            node.get("kind") == "planner" and node.get("role") == "planner"
            for node in created.values()
        ):
            return _validate_materialized_horizon_successor(
                patch=patch,
                created=created,
                edges=edges,
                projection=projection,
                diagnostics=diagnostics,
            )
        return None
    diagnostics["effectful_node_ids"] = sorted(effectful_ids)
    if len(effectful_ids) != 1:
        return (
            f"patch {patch.patch_id} reliable-plan sequential profile requires exactly one "
            "effectful batch per horizon",
            {**diagnostics, "violation": "non_sequential_effectful_horizon"},
        )
    if parent.get("semantic_stage") != "successor_planning":
        return (
            f"patch {patch.patch_id} effectful batch may only be proposed by the verified-plan "
            "successor planner",
            {**diagnostics, "violation": "unauthorized_effectful_proposer"},
        )
    parent_horizon = parent.get("planning_horizon")
    effectful_horizon = created[next(iter(effectful_ids))].get("planning_horizon")
    if isinstance(parent_horizon, int) and effectful_horizon != parent_horizon:
        return (
            f"patch {patch.patch_id} effectful batch horizon must match its proposing "
            "successor planner",
            {
                **diagnostics,
                "violation": "non_sequential_effectful_horizon",
                "proposer_horizon": parent_horizon,
                "effectful_horizon": effectful_horizon,
            },
        )
    verification_binding = input_bindings_for_node_view(projection, patch.proposed_by_node_id).get(
        "verification_report"
    )
    record_ids = verification_binding.record_ids if verification_binding is not None else []
    records = record_payloads_view(projection)
    passed_reports = [
        record_id
        for record_id in record_ids
        if (record := records.get(record_id)) is not None
        and record.get("record_type") == "verification_report"
        and (
            record.get("outcome") == "passed"
            or (
                isinstance(record.get("value"), dict)
                and cast(dict[str, Any], record["value"]).get("outcome") == "passed"
            )
        )
    ]
    if not passed_reports:
        return (
            f"patch {patch.patch_id} effectful batch requires a durably bound passed "
            "verification_report on successor {patch.proposed_by_node_id}",
            {
                **diagnostics,
                "violation": "missing_bound_passed_verification",
                "bound_verification_record_ids": record_ids,
            },
        )
    parent_horizon = parent.get("planning_horizon")
    if isinstance(parent_horizon, int) and parent_horizon > 1:
        typed_records = output_record_payloads_view(projection)
        predecessor_reports = [
            record_id
            for record_id in passed_reports
            if isinstance((record := typed_records.get(record_id)), VerificationReportRecord)
            and (producer := node_payload_view(projection, record.producer_node_id)) is not None
            and producer.get("semantic_stage") in {"effectful_batch", "corrective_work"}
            and producer.get("planning_horizon") == parent_horizon - 1
        ]
        if not predecessor_reports:
            return (
                f"patch {patch.patch_id} successor horizon requires accepted evidence from "
                "the immediately preceding effectful horizon",
                {
                    **diagnostics,
                    "violation": "missing_sequential_predecessor_evidence",
                    "proposer_horizon": parent_horizon,
                    "bound_verification_record_ids": record_ids,
                },
            )
    plan_edges = [
        edge
        for edge in edges
        if edge.get("to_node_id") in effectful_ids and edge.get("to_port") == "semantic_artifact"
    ]
    verification_edges = [
        edge
        for edge in edges
        if edge.get("to_node_id") in effectful_ids and edge.get("to_port") == "verification_report"
    ]
    effective_plan_record_ids: list[str] = []
    effective_report_ids: list[str] = []
    lineage_verified_report_ids: list[str] = []
    typed_records = output_record_payloads_view(projection)
    for effectful_id in sorted(effectful_ids):
        node_plan_edges = [edge for edge in plan_edges if edge.get("to_node_id") == effectful_id]
        node_verification_edges = [
            edge for edge in verification_edges if edge.get("to_node_id") == effectful_id
        ]
        if len(node_plan_edges) != 1 or len(node_verification_edges) != 1:
            continue
        effective_plans = _effective_edge_backfill_record_ids(projection, node_plan_edges[0])
        effective_reports = _effective_edge_backfill_record_ids(
            projection, node_verification_edges[0]
        )
        effective_plan_record_ids.extend(effective_plans)
        effective_report_ids.extend(effective_reports)
        if len(effective_plans) != 1 or len(effective_reports) != 1:
            continue
        plan_record_id = effective_plans[0]
        report_record_id = effective_reports[0]
        plan = typed_records.get(plan_record_id)
        report = typed_records.get(report_record_id)
        if (
            isinstance(plan, SemanticArtifactRecord)
            and plan.value.authority_status == "accepted"
            and isinstance(report, VerificationReportRecord)
            and report.outcome == "passed"
            and plan_record_id in report.evaluated_record_ids
        ):
            lineage_verified_report_ids.append(report_record_id)
    diagnostics.update(
        {
            "bound_verification_record_ids": sorted(record_ids),
            "accepted_plan_record_ids": effective_plan_record_ids,
            "effective_plan_record_ids": effective_plan_record_ids,
            "effective_verification_record_ids": effective_report_ids,
            "lineage_verified_report_ids": lineage_verified_report_ids,
            "plan_source_ports": sorted(
                {f"{edge.get('from_node_id')}.{edge.get('from_port')}" for edge in plan_edges}
            ),
            "verification_source_ports": sorted(
                {
                    f"{edge.get('from_node_id')}.{edge.get('from_port')}"
                    for edge in verification_edges
                }
            ),
        }
    )
    if (not isinstance(parent_horizon, int) or parent_horizon <= 1) and not set(
        lineage_verified_report_ids
    ).intersection(passed_reports):
        return (
            f"patch {patch.patch_id} first effectful horizon must consume the exact plan "
            "verification bound to its successor planner",
            {**diagnostics, "violation": "unverified_exact_plan_lineage"},
        )
    if (
        len(effective_plan_record_ids) != len(effectful_ids)
        or len(effective_report_ids) != len(effectful_ids)
        or len(lineage_verified_report_ids) != len(effectful_ids)
    ):
        return (
            f"patch {patch.patch_id} effectful batch requires a bound passing verification "
            "report that evaluated the exact accepted plan artifact used by the batch",
            {**diagnostics, "violation": "unverified_exact_plan_lineage"},
        )
    return _validate_materialized_horizon_successor(
        patch=patch,
        created=created,
        edges=edges,
        projection=projection,
        diagnostics=diagnostics,
    )


def _decision_successor_authority_error(
    projection: GraphProjection,
    proposed_by_node_id: str,
    created: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> str | None:
    """Validate continuation authority independently of its operation constructor."""
    successors = {
        node_id: node
        for node_id, node in created.items()
        if node.get("semantic_stage") == "successor_planning"
    }
    workers = [
        node
        for node in created.values()
        if node.get("kind") == "worker"
        and node.get("semantic_stage") in {"effectful_batch", "corrective_work"}
    ]
    if not successors or not workers:
        return None
    applicability = resolve_decision_applicability(projection, proposed_by_node_id)
    if applicability is None:
        return None
    try:
        if applicability.family == "batch_decision":
            batch = resolve_batch_decision_context(projection, proposed_by_node_id)
            plan = batch.accepted_plan
            plan_id = batch.plan_record_id
            verifier_id = batch.plan_verification_record_id
            horizon = batch.planning_horizon
            requirements = batch.plan_requirement_record_ids
        elif applicability.family == "correction_decision":
            correction = resolve_correction_decision_context(projection, proposed_by_node_id)
            if correction.plan_verification_record_id is None:
                return "decision successor lacks a verified baseline plan"
            plan = correction.plan
            plan_id = correction.plan_record_id
            verifier_id = correction.plan_verification_record_id
            horizon = correction.planning_horizon
            requirements = correction.plan_requirement_record_ids
        else:
            return "decision successor lacks a batch judgment owner"
    except DecisionContractResolutionError as exc:
        return f"decision successor owner is invalid: {exc}"
    if plan_id not in accepted_implementation_plan_records(projection):
        return "decision successor owner selected a superseded or foreign plan"
    if horizon >= len(plan.batches):
        return "decision successor cannot advance beyond its exact plan"
    selected = plan.batches[horizon]
    records = output_record_payloads_view(projection)
    expected = {
        "semantic_artifact": plan_id,
        "plan_verification_report": verifier_id,
        **{
            f"requirement_{index}": requirements[alias]
            for index, alias in enumerate(selected.requirements, 1)
        },
    }
    for node_id, node in successors.items():
        if (
            node.get("planning_horizon") != horizon + 1
            or node.get("scope") != selected.key
            or node.get("reliable_plan_remaining_horizons") != len(plan.batches) - horizon
        ):
            return "decision successor must retain its exact next-batch horizon and scope"
        incoming = [edge for edge in edges if edge.get("to_node_id") == node_id]
        requirement_ports = {
            str(edge.get("to_port"))
            for edge in incoming
            if str(edge.get("to_port", "")).startswith("requirement_")
        }
        if requirement_ports != {port for port in expected if port.startswith("requirement_")}:
            return "decision successor must retain its exact next-batch requirements"
        for port, record_id in expected.items():
            bound = [edge for edge in incoming if edge.get("to_port") == port]
            record = records.get(record_id)
            if len(bound) != 1 or record is None:
                return "decision successor requires exactly one edge per authority input"
            edge = bound[0]
            selector = edge.get("accepted_record_selector")
            if (
                not isinstance(selector, dict)
                or cast(dict[str, Any], selector).get("record_id") != record_id
                or edge.get("from_node_id") != record.producer_node_id
                or edge.get("from_port") != record.port
                or edge.get("required") is False
            ):
                return (
                    "decision successor must bind the owner's exact plan, verifier and requirements"
                )
    return None


def _validate_reliable_plan_amendment_topology(
    *,
    patch: PatchEnvelope,
    created: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    projection: GraphProjection,
    diagnostics: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """Validate a same-horizon verifier gate without admitting replacement work."""
    parent = node_payload_view(projection, patch.proposed_by_node_id) or {}
    parent_horizon = parent.get("planning_horizon")
    successors = {
        node_id: node
        for node_id, node in created.items()
        if node.get("kind") == "planner"
        and node.get("role") == "planner"
        and node.get("semantic_stage") == "successor_planning"
    }
    verifiers = {
        node_id: node
        for node_id, node in created.items()
        if node.get("kind") == "verifier" and node.get("semantic_stage") == "plan_verification"
    }
    recoveries = {
        node_id: node
        for node_id, node in created.items()
        if node.get("kind") == "planner" and node.get("role") == "gap_planner"
    }
    if len(successors) != 1 or len(verifiers) != 1 or len(recoveries) != 1:
        return (
            f"patch {patch.patch_id} plan amendment requires one verifier, replacement "
            "successor, and failed-verification recovery",
            {**diagnostics, "violation": "invalid_plan_amendment_topology"},
        )
    expected_ids = {*successors, *verifiers, *recoveries}
    if set(created) != expected_ids:
        return (
            f"patch {patch.patch_id} plan amendment cannot publish work or finalization effects",
            {**diagnostics, "violation": "preverification_effectful_work"},
        )
    successor_id, successor = next(iter(successors.items()))
    verifier_id, verifier = next(iter(verifiers.items()))
    recovery_id = next(iter(recoveries))
    amendment_record_id = successor.get("accepted_plan_amendment_record_id")
    remaining = successor.get("reliable_plan_remaining_horizons")
    dynamic = routine_snapshot_dynamic_feature_view(projection) or {}
    patch_budget = dynamic.get("patch_budget")
    if (
        not isinstance(parent_horizon, int)
        or isinstance(parent_horizon, bool)
        or successor.get("planning_horizon") != parent_horizon
        or verifier.get("accepted_plan_amendment_record_id") != amendment_record_id
        or not isinstance(amendment_record_id, str)
        or not isinstance(remaining, int)
        or isinstance(remaining, bool)
        or remaining < 1
        or not isinstance(patch_budget, int)
        or isinstance(patch_budget, bool)
        or parent_horizon - 1 + remaining > patch_budget
    ):
        return (
            f"patch {patch.patch_id} plan amendment exceeds same-horizon frozen authority",
            {**diagnostics, "violation": "invalid_plan_amendment_authority"},
        )
    plan_edges = [
        edge
        for edge in edges
        if edge.get("from_node_id") == patch.proposed_by_node_id
        and edge.get("from_port") == "semantic_artifact"
        and edge.get("accepted_record_selector", {}).get("record_id") == amendment_record_id
    ]
    if {(edge.get("to_node_id"), edge.get("to_port")) for edge in plan_edges} != {
        (verifier_id, "semantic_artifact"),
        (successor_id, "semantic_artifact"),
    }:
        return (
            f"patch {patch.patch_id} plan amendment must bind the exact superseding plan",
            {**diagnostics, "violation": "unbound_plan_amendment"},
        )
    plan_passed_edges = [
        edge
        for edge in edges
        if edge.get("from_node_id") == verifier_id
        and edge.get("from_port") == "verification_report"
        and edge.get("to_node_id") == successor_id
        and edge.get("to_port") == "plan_verification_report"
        and _selector_field(edge, "outcome") == "passed"
    ]
    parent_horizon_binding = input_bindings_for_node_view(
        projection, patch.proposed_by_node_id
    ).get("verification_report")
    parent_horizon_record_ids = (
        parent_horizon_binding.record_ids if parent_horizon_binding is not None else []
    )
    typed_records = output_record_payloads_view(projection)
    prior_horizon_producers = {
        record.producer_node_id
        for record_id in parent_horizon_record_ids
        if isinstance((record := typed_records.get(record_id)), VerificationReportRecord)
        and record.outcome == "passed"
    }
    expected_horizon_producers = {verifier_id} if parent_horizon == 1 else prior_horizon_producers
    horizon_passed_edges = [
        edge
        for edge in edges
        if edge.get("from_node_id") in expected_horizon_producers
        and edge.get("from_port") == "verification_report"
        and edge.get("to_node_id") == successor_id
        and edge.get("to_port") == "verification_report"
        and _selector_field(edge, "outcome") == "passed"
    ]
    failed_edges = [
        edge
        for edge in edges
        if edge.get("from_node_id") == verifier_id
        and edge.get("from_port") == "verification_report"
        and edge.get("to_node_id") == recovery_id
        and edge.get("to_port") == "verification_evidence"
        and _selector_contains_verification_outcome(edge, "failed")
    ]
    if (
        len(plan_passed_edges) != 1
        or len(horizon_passed_edges) != 1
        or len(expected_horizon_producers) != 1
        or len(failed_edges) != 1
    ):
        return (
            f"patch {patch.patch_id} plan amendment replacement must remain verifier gated",
            {**diagnostics, "violation": "amendment_successor_not_verifier_gated"},
        )
    return None


def _validate_materialized_horizon_successor(
    *,
    patch: PatchEnvelope,
    created: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    projection: GraphProjection,
    diagnostics: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """Validate a successor created with or after its bounded batch topology."""
    created_successors = {
        node_id: node
        for node_id, node in created.items()
        if node.get("kind") == "planner"
        and node.get("role") == "planner"
        and node.get("semantic_stage") == "successor_planning"
    }
    if not created_successors:
        return None

    parent = node_payload_view(projection, patch.proposed_by_node_id) or {}
    parent_horizon = parent.get("planning_horizon")
    if not isinstance(parent_horizon, int):
        return (
            f"patch {patch.patch_id} reliable-plan successor proposer requires a planning horizon",
            {**diagnostics, "violation": "invalid_successor_horizon"},
        )

    known_payloads = {
        node_id: payload
        for node_id in node_kinds_view(projection)
        if (payload := node_payload_view(projection, node_id)) is not None
    }
    all_payloads = {**known_payloads, **created}
    horizon_workers = {
        node_id: node
        for node_id, node in all_payloads.items()
        if node.get("kind") == "worker"
        and node.get("semantic_stage") == "effectful_batch"
        and node.get("planning_horizon") == parent_horizon
    }
    if len(horizon_workers) != 1:
        return (
            f"patch {patch.patch_id} reliable-plan successor cannot advance without "
            "exactly one materialized bounded effectful batch",
            {
                **diagnostics,
                "violation": "empty_sequential_horizon",
                "materialized_effectful_node_ids": sorted(horizon_workers),
                "proposer_horizon": parent_horizon,
            },
        )

    batch_worker = next(iter(horizon_workers.values()))
    batch_id = batch_worker.get("declared_batch_id")
    region_id = batch_worker.get("task_region_id")
    batch_verifiers = {
        node_id
        for node_id, node in all_payloads.items()
        if node.get("kind") == "verifier"
        and node.get("semantic_stage") == "effectful_batch"
        and node.get("planning_horizon") == parent_horizon
        and node.get("declared_batch_id") == batch_id
        and node.get("task_region_id") == region_id
    }
    expected_horizon = parent_horizon + 1
    all_next_successors = {
        node_id
        for node_id, node in all_payloads.items()
        if node.get("kind") == "planner"
        and node.get("role") == "planner"
        and node.get("semantic_stage") == "successor_planning"
        and node.get("planning_horizon") == expected_horizon
    }
    if len(created_successors) != 1 or len(all_next_successors) != 1:
        return (
            f"patch {patch.patch_id} reliable-plan horizon requires exactly one successor planner",
            {
                **diagnostics,
                "violation": "missing_or_ambiguous_successor",
                "successor_node_ids": sorted(all_next_successors),
            },
        )

    successor_id, successor = next(iter(created_successors.items()))
    if successor.get("planning_horizon") != expected_horizon:
        return (
            f"patch {patch.patch_id} reliable-plan successor horizon must immediately follow "
            "its materialized batch",
            {
                **diagnostics,
                "violation": "invalid_successor_horizon",
                "proposer_horizon": parent_horizon,
                "successor_horizon": successor.get("planning_horizon"),
            },
        )
    successor_edges = [
        edge
        for edge in edges
        if edge.get("from_node_id") in batch_verifiers
        and edge.get("from_port") == "verification_report"
        and edge.get("to_node_id") == successor_id
        and edge.get("to_port") == "verification_report"
        and _selector_field(edge, "outcome") == "passed"
    ]
    if len(batch_verifiers) != 1 or len(successor_edges) != 1:
        return (
            f"patch {patch.patch_id} reliable-plan successor must be bound to its bounded "
            "batch verifier's passed verification_report",
            {
                **diagnostics,
                "violation": "successor_not_batch_pass_gated",
                "batch_verifier_node_ids": sorted(batch_verifiers),
                "successor_node_id": successor_id,
            },
        )
    return None


def _reliable_plan_initial_contract_error(
    *,
    discovery_id: str,
    discovery: dict[str, Any],
    verifier_id: str,
    verifier: dict[str, Any],
    successor_id: str,
    successor: dict[str, Any],
) -> tuple[str, str] | None:
    """Validate the concrete identities/contracts of the initial three nodes."""
    if discovery.get("kind") != "worker" or discovery.get("role") != "discovery":
        return "invalid_discovery_contract", f"discovery node {discovery_id} kind/role"
    if discovery.get("access_mode") != "read_only" or _has_effectful_resource_claim(discovery):
        return "invalid_discovery_contract", f"discovery node {discovery_id} read-only authority"
    if not _has_required_port(discovery, "outputs", "semantic_artifact", "SemanticArtifact"):
        return "invalid_discovery_contract", f"discovery node {discovery_id} output contract"

    if verifier.get("kind") != "verifier" or verifier.get("role") != "verifier":
        return "invalid_plan_verifier_contract", f"plan verifier {verifier_id} kind/role"
    if _has_effectful_resource_claim(verifier) or not _has_required_port(
        verifier, "inputs", "semantic_artifact", "SemanticArtifact"
    ):
        return "invalid_plan_verifier_contract", f"plan verifier {verifier_id} input contract"
    if not _has_required_port(verifier, "outputs", "verification_report", "VerificationReport"):
        return "invalid_plan_verifier_contract", f"plan verifier {verifier_id} output contract"

    if successor.get("kind") != "planner" or successor.get("role") != "planner":
        return "invalid_successor_contract", f"successor node {successor_id} kind/role"
    if successor.get("planning_horizon") != 1 or _has_effectful_resource_claim(successor):
        return "invalid_successor_contract", f"successor node {successor_id} horizon/authority"
    if not _has_required_port(successor, "inputs", "verification_report", "VerificationReport"):
        return "invalid_successor_contract", f"successor node {successor_id} input contract"
    return None


def _has_required_port(
    node: dict[str, Any],
    field_name: str,
    port: str,
    schema: str,
) -> bool:
    return any(
        item.get("port") == port
        and item.get("schema") == schema
        and item.get("required") is not False
        for item in _port_dicts(node.get(field_name))
    )


def _has_effectful_resource_claim(node: dict[str, Any]) -> bool:
    authority = node.get("authority")
    if not isinstance(authority, dict):
        return False
    claims = cast(dict[str, Any], authority).get("resource_claims")
    if not isinstance(claims, list):
        return False
    return any(
        isinstance(claim, dict)
        and cast(dict[str, Any], claim).get("mode") in {"write", "review_write", "external"}
        for claim in cast(list[Any], claims)
    )


def _effective_edge_backfill_record_ids(
    projection: GraphProjection,
    edge: dict[str, Any],
) -> list[str]:
    """Mirror deterministic edge-backfill merge semantics used during patch apply."""
    source = edge.get("from_node_id")
    port = edge.get("from_port")
    if not isinstance(source, str) or not isinstance(port, str) or source == "*":
        return []
    records = output_records_by_node_port_view(projection).get(source, {}).get(port, [])
    policy = binding_policy(edge.get("binding_policy"), None)
    bound: list[str] = []
    for record in records:
        payload = record.model_dump(mode="json")
        record_id = payload.get("record_id")
        if not isinstance(record_id, str) or not record_selector_matches(
            edge.get("accepted_record_selector"), payload
        ):
            continue
        bound = merge_bound_record_ids(
            policy,
            bound,
            [record_id],
            supersedes_record_id=payload.get("supersedes_record_id"),
        )
    return bound


def semantic_stage_diagnostics(
    patch_id: str,
    ops: list[dict[str, Any]],
    projection: GraphProjection,
) -> dict[str, Any]:
    created = _created_nodes_by_id(ops)
    schema_keys = sorted(
        f"{schema_id}@{version}"
        for schema_id, version in semantic_schema_declarations_view(projection)
    )
    requested_schemas = sorted(
        {
            f"{node.get('semantic_schema_id')}@{node.get('semantic_schema_version')}"
            for node in created.values()
            if node.get("semantic_schema_id") is not None
            or node.get("semantic_schema_version") is not None
        }
    )
    return {
        "patch_id": patch_id,
        "invariant": "semantic_stage_topology",
        "node_ids": sorted(created),
        "ports": sorted(
            {
                f"{edge.get('from_node_id')}.{edge.get('from_port')}->"
                f"{edge.get('to_node_id')}.{edge.get('to_port')}"
                for edge in ops
                if edge.get("op") == "create_edge"
            }
        ),
        "requested_schemas": requested_schemas,
        "accepted_schemas": schema_keys,
        "missing_schemas": sorted(set(requested_schemas) - set(schema_keys)),
    }


def _corrective_evidence_error(
    node_id: str,
    node: dict[str, Any],
    edges: list[dict[str, Any]],
    projection: GraphProjection,
    *,
    proposed_by_node_id: str,
) -> str | None:
    incoming = [edge for edge in edges if edge.get("to_node_id") == node_id]
    records = record_payloads_view(projection)

    exact: dict[str, list[dict[str, Any]]] = {
        "verification_report": [],
        "check_result": [],
        "classified_gap": [],
    }
    for edge in incoming:
        to_port = edge.get("to_port")
        if to_port not in exact:
            continue
        source = edge.get("from_node_id")
        record_id = _selector_field(edge, "record_id")
        if not isinstance(source, str) or not isinstance(record_id, str):
            return f"corrective worker {to_port} edge requires an exact immutable record_id"
        payload = records.get(record_id)
        promised_current_gap = (
            to_port == "classified_gap"
            and source == proposed_by_node_id
            and any(
                lease.node_id == proposed_by_node_id
                and lease.state == "active"
                and record_id == f"classified-gap-{lease.execution_id}"
                for lease in leases_view(projection).values()
            )
        )
        if payload is None and promised_current_gap:
            promised_cited_ids = [
                record_id
                for binding in input_bindings_for_node_view(
                    projection, proposed_by_node_id
                ).values()
                for record_id in binding.record_ids
            ]
            for cited_id in tuple(promised_cited_ids):
                cited_record = records.get(cited_id)
                evaluated_ids = (
                    cited_record.get("evaluated_record_ids")
                    if isinstance(cited_record, dict)
                    else None
                )
                if isinstance(evaluated_ids, list):
                    promised_cited_ids.extend(
                        item for item in cast(list[Any], evaluated_ids) if isinstance(item, str)
                    )
            payload = {
                "record_id": record_id,
                "producer_node_id": source,
                "record_type": "gap_classification",
                "value": {"classification": "corrective_work_required"},
                "provenance": {"evaluated_record_ids": promised_cited_ids},
            }
        if payload is None or payload.get("producer_node_id") != source:
            return f"corrective worker {to_port} record must exist and match its edge producer"
        exact[cast(str, to_port)].append(payload)

    failed_reports = exact["verification_report"]
    failed_checks = exact["check_result"]
    gap_records = exact["classified_gap"]
    if len(failed_reports) != 1:
        return "corrective worker requires one exact failed verification record"
    if not failed_checks:
        return "corrective worker requires exact failed check records"
    if len(gap_records) != 1:
        return "corrective worker requires one accepted gap analysis record"
    expected_report_id = node.get("failed_verification_record_id")
    expected_check_ids = node.get("evidence_check_record_ids", node.get("failed_check_record_ids"))
    expected_gap_id = node.get("classified_gap_record_id")
    if expected_report_id != failed_reports[0].get("record_id"):
        return "corrective worker verification binding does not match its immutable record ID"
    typed_expected_check_ids: set[str] = (
        {item for item in cast(list[Any], expected_check_ids) if isinstance(item, str)}
        if isinstance(expected_check_ids, list)
        else set()
    )
    if not isinstance(expected_check_ids, list) or typed_expected_check_ids != {
        check.get("record_id") for check in failed_checks
    }:
        return "corrective worker check bindings do not match their immutable record IDs"
    if expected_gap_id != gap_records[0].get("record_id"):
        return "corrective worker gap binding does not match its immutable record ID"
    correction_trigger = node.get("correction_trigger", "failed_batch")
    expected_report_outcome = (
        "passed" if correction_trigger == "failed_final_acceptance" else "failed"
    )
    expected_check_status = (
        "passed"
        if correction_trigger in {"failed_final_audit", "failed_semantic_verification"}
        else "failed"
    )
    if (
        failed_reports[0].get("record_type") != "verification_report"
        or _terminal_value(failed_reports[0], "outcome") != expected_report_outcome
    ):
        return "corrective verification record has the wrong terminal outcome"
    if any(
        check.get("record_type") != "check_result"
        or _terminal_value(check, "status") != expected_check_status
        for check in failed_checks
    ):
        return "corrective check records have the wrong terminal status"
    if "evidence_check_record_ids" in node:
        failed_check_ids = node.get("failed_check_record_ids")
        actual_failed_ids = {
            check.get("record_id")
            for check in failed_checks
            if _terminal_value(check, "status") == "failed"
        }
        if (
            not isinstance(failed_check_ids, list)
            or len(cast(list[Any], failed_check_ids)) != len(actual_failed_ids)
            or set(cast(list[Any], failed_check_ids)) != actual_failed_ids
        ):
            return "corrective failed check IDs must identify only failed mechanical checks"
    if correction_trigger == "failed_semantic_verification":
        report = failed_reports[0]
        verifier = node_payload_view(projection, cast(str, report.get("producer_node_id"))) or {}
        if (
            not {check.get("record_id") for check in failed_checks}.issubset(
                set(report.get("evaluated_record_ids") or [])
            )
            or any(
                (
                    producer := node_payload_view(
                        projection, cast(str, check.get("producer_node_id"))
                    )
                    or {}
                ).get("declared_batch_id")
                != node.get("declared_batch_id")
                or producer.get("task_region_id") != verifier.get("task_region_id")
                for check in failed_checks
            )
            or verifier.get("semantic_stage") not in {"effectful_batch", "corrective_work"}
        ):
            return (
                "semantic correction requires exact same-batch checks cited by its failed verifier"
            )
    if gap_records[0].get("record_type") not in {"gap_classification", "classified_gap"} or (
        _terminal_value(gap_records[0], "classification") != "corrective_work_required"
    ):
        return "corrective gap analysis must be accepted corrective_work_required evidence"
    candidate_id = failed_reports[0].get("candidate_id")
    if not isinstance(candidate_id, str) or any(
        check.get("candidate_id") != candidate_id for check in failed_checks
    ):
        return "corrective verification and checks must cite the same failed candidate"
    required_ids = {
        cast(str, record["record_id"])
        for record in [*failed_reports, *failed_checks]
        if isinstance(record.get("record_id"), str)
    }
    provenance = gap_records[0].get("provenance")
    cited_ids: set[str] = (
        {
            item
            for item in cast(
                list[Any], cast(dict[str, Any], provenance).get("evaluated_record_ids", [])
            )
            if isinstance(item, str)
        }
        if isinstance(provenance, dict)
        else set()
    )
    if not required_ids.issubset(cited_ids):
        return "corrective gap analysis must cite exact failed verification and check records"
    return None


def _terminal_value(payload: dict[str, Any], field: str) -> Any:
    direct = payload.get(field)
    if direct is not None:
        return direct
    value = payload.get("value")
    return cast(dict[str, Any], value).get(field) if isinstance(value, dict) else None


def _plan_amendment_error(projection: GraphProjection, record_id: Any, batch_id: str) -> str | None:
    if not isinstance(record_id, str):
        return f"batch {batch_id} is not declared by the accepted plan"
    records = output_record_payloads_view(projection)
    record = records.get(record_id)
    if not isinstance(record, SemanticArtifactRecord):
        return "accepted_plan_amendment_record_id must resolve to a semantic artifact"
    content = semantic_artifact_content(record)
    if (
        record.value.authority_status != "accepted"
        or record.value.semantic_role != "plan_amendment"
        or content is None
        or validate_semantic_artifact_content(record, semantic_schema_declarations_view(projection))
        is not None
    ):
        return "plan amendment must be an accepted typed plan_amendment artifact"
    if node_kinds_view(projection).get(record.producer_node_id) != "planner" or (
        node_roles_view(projection).get(record.producer_node_id) not in {"planner", "gap_planner"}
    ):
        return "plan amendment must be produced by an authorized planner"
    amended_plan_id = content.get("amends_plan_record_id")
    amended_plan = (
        accepted_implementation_plan_records(projection).get(amended_plan_id)
        if isinstance(amended_plan_id, str)
        else None
    )
    if not isinstance(amended_plan, SemanticArtifactRecord) or (
        amended_plan.value.authority_status != "accepted"
    ):
        return "plan amendment must relate to an accepted plan artifact"
    provenance = record.value.provenance
    if amended_plan_id not in record.value.source_record_ids or (
        provenance.get("source_plan_record_id") != amended_plan_id
    ):
        return "plan amendment must preserve exact source-plan lineage and provenance"
    cited_verification_id = provenance.get("plan_verification_record_id")
    verification = (
        records.get(cited_verification_id) if isinstance(cited_verification_id, str) else None
    )
    if (
        cited_verification_id not in record.value.source_record_ids
        or not isinstance(verification, VerificationReportRecord)
        or verification.outcome != "passed"
        or amended_plan_id not in verification.evaluated_record_ids
    ):
        return "plan amendment must cite the exact passing verification of its source plan"
    raw_batches = content.get("batch_ids")
    if (
        not isinstance(raw_batches, Sequence)
        or isinstance(raw_batches, (str, bytes))
        or batch_id not in raw_batches
    ):
        return f"accepted plan amendment does not declare batch {batch_id}"
    return None


def _effectful_batch_shape_error(
    worker_id: str,
    batch_id: str,
    region_id: str,
    edges: list[dict[str, Any]],
    payloads: dict[str, dict[str, Any]],
) -> str | None:
    incoming = [edge for edge in edges if edge.get("to_node_id") == worker_id]
    if not any(
        edge.get("to_port") == "semantic_artifact"
        and _selector_field(edge, "record_type") == "semantic_artifact"
        and _selector_field(edge, "authority_status") == "accepted"
        for edge in incoming
    ):
        return f"effectful batch {batch_id} requires its accepted plan artifact"
    verification_edges = [
        edge
        for edge in incoming
        if edge.get("to_port") == "verification_report"
        and _selector_field(edge, "outcome") == "passed"
    ]
    if not verification_edges:
        return f"effectful batch {batch_id} requires accepted plan verification"
    if not all(
        payloads.get(cast(str, edge.get("from_node_id")), {}).get("semantic_stage")
        == "plan_verification"
        for edge in verification_edges
        if isinstance(edge.get("from_node_id"), str)
    ):
        return f"effectful batch {batch_id} plan verification source is not semantic"

    verifier_ids = {
        node_id
        for node_id, payload in payloads.items()
        if payload.get("kind") == "verifier"
        and payload.get("task_region_id") == region_id
        and payload.get("declared_batch_id") == batch_id
    }
    if not verifier_ids:
        return f"effectful batch {batch_id} requires an independent verifier"
    check_ids = {
        node_id
        for node_id, payload in payloads.items()
        if payload.get("kind") == "check"
        and payload.get("task_region_id") == region_id
        and payload.get("declared_batch_id") == batch_id
    }
    if not check_ids:
        return f"effectful batch {batch_id} requires deterministic checks"
    for verifier_id in verifier_ids:
        verifier_incoming = [edge for edge in edges if edge.get("to_node_id") == verifier_id]
        if not any(
            edge.get("from_node_id") == worker_id and edge.get("to_port") == "candidate_under_test"
            for edge in verifier_incoming
        ):
            return f"batch verifier {verifier_id} is not bound to its candidate"
        missing_checks = sorted(
            check_id
            for check_id in check_ids
            if not any(
                edge.get("from_node_id") == check_id
                and str(edge.get("to_port", "")).startswith("check_result")
                and _selector_accepts_terminal_check(edge)
                for edge in verifier_incoming
            )
        )
        if missing_checks:
            return f"batch verifier {verifier_id} is missing passed check evidence"
    return None


def _selector_accepts_terminal_check(edge: dict[str, Any]) -> bool:
    selector = edge.get("accepted_record_selector")
    if not isinstance(selector, dict):
        return False
    typed_selector = cast(dict[str, Any], selector)
    statuses: set[str] = set()
    if typed_selector.get("record_type") == "check_result" and isinstance(
        typed_selector.get("status"), str
    ):
        statuses.add(cast(str, typed_selector["status"]))
    raw_selectors = typed_selector.get("selectors")
    if isinstance(raw_selectors, list):
        for raw_item in cast(list[Any], raw_selectors):
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, Any], raw_item)
            status = item.get("status")
            if item.get("record_type") == "check_result" and isinstance(status, str):
                statuses.add(status)
    return {"passed", "failed"}.issubset(statuses)


def _final_gate_semantic_error(
    node_id: str,
    node: dict[str, Any],
    edges: list[dict[str, Any]],
    payloads: dict[str, dict[str, Any]],
    declared_batches: set[str],
) -> str | None:
    configured = node.get("declared_batch_ids")
    configured_ids: set[str] = (
        {item for item in cast(list[Any], configured) if isinstance(item, str)}
        if isinstance(configured, list)
        else set()
    )
    if configured_ids != declared_batches:
        expected = ", ".join(sorted(declared_batches))
        return (
            f"final gate {node_id} declared_batch_ids must exactly match the accepted plan; "
            f"expected: [{expected}]"
        )
    incoming = [edge for edge in edges if edge.get("to_node_id") == node_id]
    passed_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if isinstance(edge.get("from_node_id"), str)
        and _selector_field(edge, "outcome") == "passed"
    }
    verified_batches = {
        cast(str, payloads[source].get("declared_batch_id"))
        for source in passed_sources
        if source in payloads
        and payloads[source].get("semantic_stage") in {"effectful_batch", "corrective_work"}
        and isinstance(payloads[source].get("declared_batch_id"), str)
    }
    if verified_batches != declared_batches:
        return "final gate requires passed verification from every declared batch"
    batch_sources = {
        source
        for source in passed_sources
        if payloads.get(source, {}).get("semantic_stage") in {"effectful_batch", "corrective_work"}
    }
    for source in batch_sources:
        error = _batch_verifier_topology_error(source, edges, payloads)
        if error is not None:
            return error
    audit_sources = {
        source
        for source in passed_sources
        if payloads.get(source, {}).get("semantic_stage") == "final_audit"
    }
    if not audit_sources:
        return "final gate requires a passed final independent audit"
    acceptance_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if isinstance(edge.get("from_node_id"), str)
        and _selector_field(edge, "status") == "passed"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("kind") == "check"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("semantic_stage")
        == "final_acceptance"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("command_binding")
        == "dynamic_feature_acceptance"
    }
    if len(acceptance_sources) != 1:
        return "final gate requires exactly one passed dynamic feature acceptance receipt"
    acceptance_source = next(iter(acceptance_sources))
    acceptance_incoming_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in edges
        if edge.get("to_node_id") == acceptance_source
        and isinstance(edge.get("from_node_id"), str)
        and _selector_field(edge, "outcome") == "passed"
    }
    if not batch_sources.issubset(acceptance_incoming_sources):
        return "dynamic feature acceptance must consume passed verification from every batch"
    for audit_source in audit_sources:
        audit_incoming_sources = {
            cast(str, edge.get("from_node_id"))
            for edge in edges
            if edge.get("to_node_id") == audit_source
            and isinstance(edge.get("from_node_id"), str)
            and _selector_field(edge, "outcome") == "passed"
        }
        if not batch_sources.issubset(audit_incoming_sources):
            return "final audit must consume passed verification from every batch verifier"
        audit_acceptance_sources = {
            cast(str, edge.get("from_node_id"))
            for edge in edges
            if edge.get("to_node_id") == audit_source
            and isinstance(edge.get("from_node_id"), str)
            and _selector_field(edge, "status") == "passed"
        }
        if acceptance_source not in audit_acceptance_sources:
            return "final audit must consume the passed dynamic feature acceptance receipt"
    return None


def _batch_verifier_topology_error(
    verifier_id: str,
    edges: list[dict[str, Any]],
    payloads: dict[str, dict[str, Any]],
) -> str | None:
    verifier = payloads.get(verifier_id, {})
    if verifier.get("kind") != "verifier":
        return "final gate batch evidence must come from a verifier"
    batch_id = verifier.get("declared_batch_id")
    region_id = verifier.get("task_region_id")
    incoming = [edge for edge in edges if edge.get("to_node_id") == verifier_id]
    worker_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if edge.get("to_port") == "candidate_under_test"
        and isinstance(edge.get("from_node_id"), str)
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("kind") == "worker"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("declared_batch_id")
        == batch_id
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("task_region_id") == region_id
    }
    if not worker_sources:
        return f"batch verifier {verifier_id} lacks its bound batch worker candidate"
    check_sources = {
        cast(str, edge.get("from_node_id"))
        for edge in incoming
        if str(edge.get("to_port", "")).startswith("check_result")
        and isinstance(edge.get("from_node_id"), str)
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("kind") == "check"
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("declared_batch_id")
        == batch_id
        and payloads.get(cast(str, edge.get("from_node_id")), {}).get("task_region_id") == region_id
        and _selector_accepts_terminal_check(edge)
    }
    if not check_sources:
        return f"batch verifier {verifier_id} lacks bound deterministic check evidence"
    return None


def _selector_field(edge: dict[str, Any], field: str) -> Any:
    selector = edge.get("accepted_record_selector")
    return cast(dict[str, Any], selector).get(field) if isinstance(selector, dict) else None


def _declares_semantic_artifact_output(node: dict[str, Any]) -> bool:
    return any(
        port.get("port") == "semantic_artifact" and port.get("schema") == "SemanticArtifact"
        for port in _port_dicts(node.get("outputs"))
    )


def _declares_required_semantic_artifact_output(node: dict[str, Any]) -> bool:
    return any(
        port.get("port") == "semantic_artifact"
        and port.get("schema") == "SemanticArtifact"
        and port.get("required") is True
        for port in _port_dicts(node.get("outputs"))
    )


def _created_nodes_by_id(ops: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    created_nodes: dict[str, dict[str, Any]] = {}
    node_specs: dict[str, tuple[str, ...]] = {
        "create_node": ("node",),
        "create_gate": ("node",),
        "create_appeal": ("node",),
        "create_revision_attempt": ("worker_node", "verifier_node"),
    }
    for op in ops:
        op_name = op.get("op")
        if not isinstance(op_name, str):
            continue
        for key in node_specs.get(op_name, ()):
            node = op.get(key)
            if not isinstance(node, dict):
                continue
            typed_node = cast(dict[str, Any], node)
            node_id = typed_node.get("node_id")
            if isinstance(node_id, str):
                created_nodes[node_id] = typed_node
    return created_nodes


def _port_dicts(raw_ports: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_ports, list):
        return []
    typed_ports = cast(list[Any], raw_ports)
    return [cast(dict[str, Any], port) for port in typed_ports if isinstance(port, dict)]


def _selector_contains_verification_outcome(edge: dict[str, Any], outcome: str) -> bool:
    selector = edge.get("accepted_record_selector")
    if not isinstance(selector, dict):
        return False
    typed_selector = cast(dict[str, Any], selector)
    selectors: list[dict[str, Any]] = [typed_selector]
    nested = typed_selector.get("selectors")
    if isinstance(nested, list):
        typed_nested = cast(list[Any], nested)
        selectors.extend(
            cast(dict[str, Any], item) for item in typed_nested if isinstance(item, dict)
        )
    return any(
        item.get("record_type") == "verification_report" and item.get("outcome") == outcome
        for item in selectors
    )
