"""Pure queries over graph projection storage.

Each query owns the physical projection access and returns values that cannot
mutate projection containers.
"""

from datetime import datetime, timedelta
from typing import Any, Literal, Mapping, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field

from orchestrator.graph.models import (
    AcceptedOutputRecordPayload,
    GraphPatchProposalRecord,
    CallbackIdempotencyEvent,
    CandidateProjection,
    CheckResultProjection,
    CheckResultRecord,
    CommandDefinitionProjection,
    CleanupRequestedProjection,
    EdgeProjection,
    EnvironmentFailureProjection,
    FileStateRecord,
    InputBindingProjection,
    LeaseProjection,
    OutputRecordAcceptedPayload,
    RequirementRecord,
    RoutineSnapshotRecord,
    SemanticSchemaDeclarationRecord,
    TypedRecordBase,
    ResourceClaimProjection,
    RegionSnapshotProjection,
    TaskRegionSnapshotAuthorityProjection,
    VerificationResultProjection,
    VerificationReportRecord,
    CandidateRecord,
    OutputRecord,
    RecoveryPlanRecord,
    VerifierVerdictProjection,
)
from orchestrator.graph.cache_authority import (
    CacheAuthorityBinding,
    CacheAuthorityPolicy,
    LEGACY_CACHE_AUTHORITY_V1,
    POLICY_VERSION,
    cache_authority_hash,
    canonicalize_cache_authority,
    has_cache_authority_carrier,
)
from orchestrator.graph.final_audit_evidence import final_audit_check_candidate_id
from orchestrator.graph.projection_collections import (
    FrozenJsonValue,
    FrozenMap,
    JsonValue,
    thaw_json,
)
from orchestrator.graph.projection_models import (
    TaskBuilderCheckpointValue,
    ApprovalDecisionValue,
    AuthorityDecisionValue,
    ClarificationValue,
    ExecutionAttemptValue,
    GraphRecordSummaryProjection,
    LifecycleInterventionHistory,
    OversightDecisionValue,
    PlannerPatchDecisionValue,
    TaskUnitValue,
)
from orchestrator.graph.projections import (
    AcceptedOutputRecord,
    GraphProjection,
    GraphRecordSummary,
    LatestRoutineSnapshotRecord,
    RecoveryNodeIndexEntry,
    requirement_freshness_facts_from_projection,
)
from orchestrator.graph.semantic_artifacts import semantic_schema_declarations
from orchestrator.graph.verification_assessment import (
    RevisionAssessment,
    RevisionEvidenceError,
    revision_assessment,
)


class EvidenceClosureError(ValueError):
    """Raised when accepted evidence cannot form a deterministic closure."""


class ClarificationIdentityAmbiguousError(ValueError):
    """A historical or unscoped clarification cannot identify one routine task."""


def clarifications_for_task(
    projection: GraphProjection, task_id: str, *, step_id: str | None = None
) -> tuple[ClarificationValue, ...]:
    """Resolve a complete routine task identity, refusing ambiguous histories."""
    values = tuple(
        value
        for value in projection.governance.clarifications_by_id.values()
        if value.task_id == task_id
    )
    owners = {value.step_id for value in values}
    if step_id is None and len(owners) > 1:
        raise ClarificationIdentityAmbiguousError(
            f"task {task_id!r} has multiple clarification owners; select step_id"
        )
    if step_id is not None and any(value.step_id is None for value in values):
        raise ClarificationIdentityAmbiguousError(
            f"historical clarification for task {task_id!r} lacks step identity"
        )
    return tuple(
        sorted(
            (value for value in values if step_id is None or value.step_id == step_id),
            key=lambda value: (value.requested_at, value.request_id),
        )
    )


def pending_clarification_for_task(
    projection: GraphProjection, task_id: str, *, step_id: str | None = None
) -> ClarificationValue | None:
    return next(
        (
            value
            for value in reversed(clarifications_for_task(projection, task_id, step_id=step_id))
            if value.responded_at is None
        ),
        None,
    )


def pending_clarifications_view(projection: GraphProjection) -> tuple[ClarificationValue, ...]:
    return tuple(
        sorted(
            (
                value
                for value in projection.governance.clarifications_by_id.values()
                if value.responded_at is None
            ),
            key=lambda value: (value.requested_at, value.request_id),
        )
    )


def clarification_decisions_for_task(
    projection: GraphProjection, task_id: str, *, step_id: str | None = None
) -> tuple[dict[str, str], ...]:
    """Give every later node the task's answered decisions in request order."""
    return tuple(
        {
            "question": decision.question,
            "decision": decision.decision,
            "rationale": decision.rationale,
        }
        for request in clarifications_for_task(projection, task_id, step_id=step_id)
        if request.responded_at is not None
        for decision in request.decisions
    )


class EvidenceClosure(BaseModel):
    """Immutable evidence citations shared by prompts, records, and validation."""

    model_config = ConfigDict(frozen=True)

    candidate_record_ids: tuple[str, ...] = ()
    file_state_record_ids: tuple[str, ...] = ()
    verification_report_record_ids: tuple[str, ...] = ()
    evaluated_record_ids: tuple[str, ...] = ()

    def citations(self) -> dict[str, list[str]]:
        return {
            field: list(values)
            for field in (
                "candidate_record_ids",
                "file_state_record_ids",
                "verification_report_record_ids",
                "evaluated_record_ids",
            )
            if (values := getattr(self, field))
        }


EvidenceConsumer = Literal["check", "verifier", "final_audit", "callback"]


def effective_active_node_ids_view(
    projection: GraphProjection,
    *,
    additionally_retired_node_ids: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Return lifecycle-aware topology nodes in deterministic graph order."""
    excluded = set(additionally_retired_node_ids)
    states = node_states_view(projection)
    return tuple(
        node_id
        for node_id in projection.nodes
        if node_id not in excluded and states.get(node_id) not in {"retired", "cancelled"}
    )


def evidence_closure_for_node(
    projection: GraphProjection,
    node_id: str,
    *,
    consumer: EvidenceConsumer = "callback",
) -> EvidenceClosure:
    """Resolve one deterministic, transitive evidence contract for a node.

    Direct verification/check/requirement inputs lead the evaluated order,
    followed by their transitive cited evidence, then directly or transitively
    identified candidate and file-state records. Unknown accepted references
    and citation cycles fail closed for every consumer.
    """
    node = node_payload_view(projection, node_id) or {}

    bindings = input_bindings_for_node_view(projection, node_id)
    candidate_ids = _record_ids_for_binding_ports(
        bindings,
        ("candidate_under_test", "candidate", "semantic_artifact"),
    )
    file_state_ids = _record_ids_for_binding_ports(
        bindings,
        ("file_state", "accepted_file_state"),
    )
    evidence_ports = tuple(
        port
        for port in sorted(bindings)
        if port
        in {
            "check_result",
            "dynamic_feature_acceptance",
            "verification_evidence",
            "verification_report",
            "verifier_check_results",
        }
        or port.startswith(("check_result_", "requirement_", "verification_report_"))
    )
    evidence_ids = _record_ids_for_binding_ports(bindings, evidence_ports)

    output_records = record_payloads_view(projection)
    file_states = file_state_records_view(projection)
    known_ids = {*output_records, *file_states}
    final_audit_candidate_ids: list[str] = []
    if consumer == "final_audit":
        for record_id in _record_ids_for_binding_ports(bindings, ("dynamic_feature_acceptance",)):
            check = output_record_payload_view(projection, record_id)
            if not isinstance(check, CheckResultRecord):
                raise EvidenceClosureError("final audit acceptance is not a check receipt")
            candidate_id = final_audit_check_candidate_id(
                check, lambda candidate: output_record_payload_view(projection, candidate)
            )
            if candidate_id is None:
                raise EvidenceClosureError(
                    "final audit acceptance has ambiguous candidate evidence"
                )
            final_audit_candidate_ids.append(candidate_id)
    for record_id in tuple(candidate_ids):
        payload = output_records.get(record_id)
        if payload is not None:
            file_state_ids.extend(_citation_ids(payload, "file_state_record_ids"))

    indirect_ids: list[str] = []
    visiting: list[str] = []
    visited: set[str] = set()

    def visit(record_id: str) -> None:
        if record_id in visiting:
            cycle = " -> ".join([*visiting[visiting.index(record_id) :], record_id])
            raise EvidenceClosureError(f"evidence citation cycle: {cycle}")
        if record_id in visited:
            return
        if record_id not in known_ids:
            # Legacy/replayed projections may retain a typed citation after its
            # record body has been compacted. Preserve the durable ID as an
            # opaque leaf; only accepted record bodies can extend the closure.
            visited.add(record_id)
            return
        visiting.append(record_id)
        payload = output_records.get(record_id)
        if payload is not None:
            candidate_ids.extend(_citation_ids(payload, "candidate_record_ids"))
            file_state_ids.extend(_citation_ids(payload, "file_state_record_ids"))
            children = _citation_ids(payload, "evaluated_record_ids")
            for child_id in children:
                if child_id not in indirect_ids:
                    indirect_ids.append(child_id)
                visit(child_id)
        visiting.pop()
        visited.add(record_id)

    for evidence_id in evidence_ids:
        visit(evidence_id)

    candidate_ids = _unique_ids(candidate_ids)
    for candidate_id in candidate_ids:
        payload = output_records.get(candidate_id)
        if payload is not None:
            file_state_ids.extend(_citation_ids(payload, "file_state_record_ids"))
    if not file_state_ids and node.get("semantic_stage") != "plan_verification":
        region_id = node.get("task_region_id")
        if isinstance(region_id, str):
            for record_id, record in file_states.items():
                record_region_id = record.task_region_id
                if not isinstance(record_region_id, str) and isinstance(
                    record.producer_node_id, str
                ):
                    record_region_id = node_task_regions_view(projection).get(
                        record.producer_node_id
                    )
                if record_region_id == region_id:
                    file_state_ids.append(record_id)

    candidate_ids = _unique_ids(candidate_ids)
    file_state_ids = _unique_ids(file_state_ids)
    evaluated_ids = _unique_ids([*evidence_ids, *indirect_ids, *candidate_ids, *file_state_ids])
    if final_audit_candidate_ids:
        candidate_ids = _unique_ids(final_audit_candidate_ids)
        file_state_ids = _unique_ids(
            [
                file_state_id
                for candidate_id in candidate_ids
                if (payload := output_records.get(candidate_id)) is not None
                for file_state_id in _citation_ids(payload, "file_state_record_ids")
            ]
        )
    return EvidenceClosure(
        candidate_record_ids=tuple(candidate_ids),
        file_state_record_ids=tuple(file_state_ids),
        verification_report_record_ids=tuple(_unique_ids(evidence_ids)),
        evaluated_record_ids=tuple(evaluated_ids),
    )


def _record_ids_for_binding_ports(
    bindings: dict[str, InputBindingProjection], ports: tuple[str, ...]
) -> list[str]:
    return _unique_ids(
        [
            record_id
            for port in ports
            if (binding := bindings.get(port)) is not None
            for record_id in binding.record_ids
        ]
    )


def _citation_ids(payload: dict[str, Any], field: str) -> list[str]:
    for source in (
        payload,
        payload.get("value"),
        payload.get("provenance"),
        payload.get("evidence"),
    ):
        if not isinstance(source, dict):
            continue
        raw_ids = cast(dict[str, Any], source).get(field)
        if raw_ids is None:
            continue
        if not isinstance(raw_ids, list):
            raise EvidenceClosureError(f"{field} must contain only record IDs")
        typed_ids = cast(list[Any], raw_ids)
        if any(not isinstance(item, str) for item in typed_ids):
            raise EvidenceClosureError(f"{field} must contain only record IDs")
        return cast(list[str], typed_ids)
    return []


def _unique_ids(record_ids: list[str]) -> list[str]:
    return list(dict.fromkeys(record_ids))


def semantic_schema_declarations_view(
    projection: GraphProjection,
) -> dict[tuple[str, int], SemanticSchemaDeclarationRecord]:
    """Return accepted semantic declarations without exposing record storage."""
    return dict(semantic_schema_declarations(projection.records.by_id))


def non_gap_planner_has_accepted_patch(projection: GraphProjection, node_id: str) -> bool:
    """Return whether a regular planner has already published an accepted patch."""
    node = projection.nodes.get(node_id)
    return (
        node is not None
        and node.spec.kind == "planner"
        and node.spec.role != "gap_planner"
        and bool(projection.planning.accepted_patch_ids_by_node.get(node_id))
    )


def non_gap_planner_completion_contract_satisfied(
    projection: GraphProjection, node_id: str
) -> bool:
    """Return whether an accepted planner patch satisfies its durable horizon contract."""
    if not non_gap_planner_has_accepted_patch(projection, node_id):
        return False
    planner = node_payload_view(projection, node_id) or {}
    if planner.get("semantic_stage") != "successor_planning":
        if not isinstance(planner.get("reliable_plan_skeleton_id"), str):
            return True
        accepted_patch_ids = set(projection.planning.accepted_patch_ids_by_node.get(node_id, ()))
        payloads = [
            payload
            for candidate_id in projection.nodes
            if (payload := node_payload_view(projection, candidate_id) or {}).get("patch_id")
            in accepted_patch_ids
        ]
        discovery_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("semantic_stage") == "discovery"
        }
        verifier_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("semantic_stage") == "plan_verification"
        }
        successor_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "planner"
            and payload.get("semantic_stage") == "successor_planning"
        }
        recovery_payloads = [
            payload
            for payload in payloads
            if payload.get("kind") == "planner" and payload.get("role") == "gap_planner"
        ]
        recovery_patch_ids = {payload.get("patch_id") for payload in recovery_payloads}
        return len(recovery_payloads) == 1 and bool(
            discovery_patch_ids & verifier_patch_ids & successor_patch_ids & recovery_patch_ids
        )

    batch_stage = (
        "corrective_work"
        if isinstance(planner.get("accepted_plan_amendment_record_id"), str)
        and isinstance(planner.get("recovery_of_record_id"), str)
        else "effectful_batch"
    )
    remaining = planner.get("reliable_plan_remaining_horizons")
    horizon = planner.get("planning_horizon")
    skeleton_id = planner.get("reliable_plan_skeleton_id")
    if (
        not isinstance(remaining, int)
        or isinstance(remaining, bool)
        or not isinstance(horizon, int)
        or isinstance(horizon, bool)
        or not isinstance(skeleton_id, str)
    ):
        return False

    accepted_patch_ids = set(projection.planning.accepted_patch_ids_by_node.get(node_id, ()))
    payloads = [
        payload
        for candidate_id in projection.nodes
        if (payload := node_payload_view(projection, candidate_id) or {}).get("patch_id")
        in accepted_patch_ids
    ]
    if not reliable_plan_successor_horizon_materialized(projection, node_id):
        return False
    if remaining > 1:
        batch_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "worker"
            and payload.get("semantic_stage") == batch_stage
            and payload.get("planning_horizon") == horizon
        }
        successor_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "planner"
            and payload.get("role") != "gap_planner"
            and payload.get("semantic_stage") == "successor_planning"
            and payload.get("planning_horizon") == horizon + 1
            and payload.get("reliable_plan_skeleton_id") == skeleton_id
        }
        recovery_payloads = [
            payload
            for payload in payloads
            if payload.get("kind") == "planner" and payload.get("role") == "gap_planner"
        ]
        recovery_patch_ids = {payload.get("patch_id") for payload in recovery_payloads}
        return len(recovery_payloads) == 1 and bool(
            batch_patch_ids & successor_patch_ids & recovery_patch_ids
        )
    if remaining == 1:
        batch_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "worker"
            and payload.get("semantic_stage") == batch_stage
            and payload.get("planning_horizon") == horizon
        }
        final_acceptance_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "check"
            and payload.get("semantic_stage") == "final_acceptance"
            and payload.get("command_binding") == "dynamic_feature_acceptance"
        }
        final_audit_patch_ids = {
            payload.get("patch_id")
            for payload in payloads
            if payload.get("kind") == "verifier" and payload.get("semantic_stage") == "final_audit"
        }
        final_gate_patch_ids = {
            payload.get("patch_id") for payload in payloads if payload.get("kind") == "final_gate"
        }
        recovery_payloads = [
            payload
            for payload in payloads
            if payload.get("kind") == "planner" and payload.get("role") == "gap_planner"
        ]
        recovery_patch_ids = {payload.get("patch_id") for payload in recovery_payloads}
        return len(recovery_payloads) == 3 and bool(
            batch_patch_ids
            & final_acceptance_patch_ids
            & final_audit_patch_ids
            & final_gate_patch_ids
            & recovery_patch_ids
        )
    return False


def reliable_plan_successor_horizon_materialized(projection: GraphProjection, node_id: str) -> bool:
    """Return whether a successor planner durably created its effectful batch."""
    planner = node_payload_view(projection, node_id) or {}
    if planner.get("semantic_stage") != "successor_planning":
        return False
    batch_stage = (
        "corrective_work"
        if isinstance(planner.get("accepted_plan_amendment_record_id"), str)
        and isinstance(planner.get("recovery_of_record_id"), str)
        else "effectful_batch"
    )
    horizon = planner.get("planning_horizon")
    skeleton_id = planner.get("reliable_plan_skeleton_id")
    accepted_patch_ids = set(projection.planning.accepted_patch_ids_by_node.get(node_id, ()))
    return any(
        payload.get("patch_id") in accepted_patch_ids
        and payload.get("kind") == "worker"
        and payload.get("semantic_stage") == batch_stage
        and (
            batch_stage != "corrective_work"
            or payload.get("recovery_of_record_id") == planner.get("recovery_of_record_id")
        )
        and payload.get("planning_horizon") == horizon
        and payload.get("reliable_plan_skeleton_id") == skeleton_id
        for candidate_id in projection.nodes
        if (payload := node_payload_view(projection, candidate_id) or {})
    )


def output_record_payload_view(
    projection: GraphProjection, record_id: str
) -> AcceptedOutputRecordPayload | None:
    """Return one independently mutable canonical output payload, if accepted.

    A bound-record lookup must not reconstruct unrelated accepted records.
    File states retain their separate public query contract.
    """
    record = projection.records.by_id.get(record_id)
    if record is None or record.record_type == "file_state":
        return None
    return OutputRecordAcceptedPayload.model_validate(
        record.model_dump(mode="json", by_alias=True)
    ).root


def output_record_payloads_view(
    projection: GraphProjection,
) -> dict[str, AcceptedOutputRecordPayload]:
    return {
        record_id: OutputRecordAcceptedPayload.model_validate(
            record.model_dump(mode="json", by_alias=True)
        ).root
        for record_id, record in projection.records.by_id.items()
        if record.record_type != "file_state"
    }


def output_record_payloads_by_type_view(
    projection: GraphProjection,
    record_types: tuple[type[TypedRecordBase], ...],
) -> dict[str, AcceptedOutputRecordPayload]:
    """Return detached matching output records in the usual projection order.

    Canonical projected records are already typed. Filter them before making
    mutable public copies so unrelated record payloads are never rebuilt.
    """
    return {
        record_id: OutputRecordAcceptedPayload.model_validate(
            record.model_dump(mode="json", by_alias=True)
        ).root
        for record_id, record in projection.records.by_id.items()
        if record.record_type != "file_state" and isinstance(record, record_types)
    }


def record_payloads_view(projection: GraphProjection) -> dict[str, dict[str, Any]]:
    """Return independent canonical payloads for all accepted graph records."""
    payloads: dict[str, dict[str, Any]] = {}
    for record_id in projection.records.by_id:
        record = _accepted_output_record(projection, record_id)
        payload = record.model_dump(
            mode="json", by_alias=True, exclude_defaults=True, exclude_none=True
        )
        # Literal envelope fields remain part of a canonical record even when
        # their value equals the concrete model's default.  Prompt hydration
        # and citations use these fields to describe a projected record without
        # reaching back into the event history.
        payload.update(
            record.model_dump(
                mode="json",
                by_alias=True,
                include={
                    "record_id",
                    "record_type",
                    "record_kind",
                    "producer_node_id",
                    "port",
                    "schema_",
                },
                exclude_none=True,
            )
        )
        payloads[record_id] = payload
    return payloads


def accepted_no_successor_patches_by_node_view(
    projection: GraphProjection,
) -> dict[str, list[str]]:
    return {
        node_id: list(ids)
        for node_id, ids in projection.planning.no_successor_patch_ids_by_node.items()
    }


def accepted_output_records_by_node_port_view(
    projection: GraphProjection,
) -> dict[str, dict[str, list[AcceptedOutputRecord]]]:
    return {
        node_id: {
            port: [
                {
                    "record_id": record_id,
                    "payload": _accepted_output_record(projection, record_id),
                }
                for record_id in record_ids
            ]
            for port, record_ids in ports.items()
        }
        for node_id, ports in projection.records.ids_by_node_port.items()
    }


def accepted_record_summaries_by_id_view(
    projection: GraphProjection,
) -> dict[str, GraphRecordSummary]:
    return {
        record_id: _graph_record_summary(summary)
        for record_id, summary in projection.records.summaries_by_id.items()
    }


def active_requirement_versions_view(projection: GraphProjection) -> dict[str, str]:
    return dict(projection.requirements.active_version_id_by_requirement)


def callback_idempotency_events_view(
    projection: GraphProjection,
) -> dict[str, CallbackIdempotencyEvent]:
    return {
        key: CallbackIdempotencyEvent.model_validate(value.model_dump(mode="json"))
        for key, value in projection.execution.callback_events_by_key.items()
    }


def execution_attempts_view(projection: GraphProjection) -> dict[str, ExecutionAttemptValue]:
    """Return immutable runner attempts keyed by external execution identity."""
    return dict(projection.execution.attempts_by_execution_id)


def check_results_view(projection: GraphProjection) -> dict[str, CheckResultProjection]:
    return {
        node_id: CheckResultProjection.model_validate(result.model_dump(mode="json"))
        for node_id, result in projection.verification.check_results_by_node.items()
    }


def cleanup_applied_ids_view(projection: GraphProjection) -> dict[str, bool]:
    return dict(projection.execution.applied_cleanup_ids)


def cleanup_requested_events_view(
    projection: GraphProjection,
) -> dict[str, CleanupRequestedProjection]:
    return {
        cleanup_id: CleanupRequestedProjection.model_validate(request.model_dump(mode="json"))
        for cleanup_id, request in projection.execution.cleanup_requests_by_id.items()
    }


def edges_view(projection: GraphProjection) -> dict[str, EdgeProjection]:
    return {
        edge_id: EdgeProjection.model_validate(edge.model_dump(mode="json"))
        for edge_id, edge in projection.topology.edges.items()
    }


def edge_by_id(projection: GraphProjection, edge_id: str) -> EdgeProjection | None:
    """Return a detached edge without rebuilding the rest of the topology."""
    edge = projection.topology.edges.get(edge_id)
    return EdgeProjection.model_validate(edge.model_dump(mode="json")) if edge is not None else None


def environment_failures_view(
    projection: GraphProjection,
) -> dict[str, EnvironmentFailureProjection]:
    return {
        task_id: EnvironmentFailureProjection.model_validate(failure.model_dump(mode="json"))
        for task_id, failure in projection.execution.environment_failures_by_task.items()
    }


def failed_verification_candidate_ids_view(projection: GraphProjection) -> dict[str, bool]:
    return dict(projection.verification.failed_candidate_ids)


def failed_verification_results_by_record_id_view(
    projection: GraphProjection,
) -> dict[str, VerificationResultProjection]:
    return {
        record_id: VerificationResultProjection.model_validate(result.model_dump(mode="json"))
        for record_id, result in projection.verification.failed_results_by_record_id.items()
    }


def file_state_records_view(projection: GraphProjection) -> dict[str, FileStateRecord]:
    return {
        record_id: FileStateRecord.model_validate(
            {
                key: value
                for key, value in record.model_dump(mode="json", by_alias=True).items()
                if key != "acceptance_identity"
            }
        )
        for record_id, record in projection.records.by_id.items()
        if isinstance(record, FileStateRecord)
    }


def input_bindings_view(
    projection: GraphProjection,
) -> dict[str, dict[str, InputBindingProjection]]:
    return {
        node_id: {
            port: InputBindingProjection.model_validate(ports[port].model_dump(mode="json"))
            for port in projection.topology.input_binding_port_order.get(node_id, ())
        }
        for node_id, ports in projection.topology.input_bindings.items()
    }


def input_bindings_for_node_view(
    projection: GraphProjection, node_id: str
) -> dict[str, InputBindingProjection]:
    """Return one node's detached bindings in their canonical port order."""
    ports = projection.topology.input_bindings.get(node_id)
    if ports is None:
        return {}
    return {
        port: InputBindingProjection.model_validate(ports[port].model_dump(mode="json"))
        for port in projection.topology.input_binding_port_order.get(node_id, ())
    }


def last_deferred_reasons_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.scheduling.last_deferred_reason
        for node_id, node in projection.nodes.items()
        if node.scheduling.last_deferred_reason is not None
    }


def leases_view(projection: GraphProjection) -> dict[str, LeaseProjection]:
    return {
        lease_id: LeaseProjection.model_validate(
            projection.execution.leases[lease_id].model_dump(
                mode="json", exclude={"grant_position"}
            )
        )
        for lease_id in projection.execution.lease_ids_in_grant_order
    }


def node_attempts_view(projection: GraphProjection) -> dict[str, int]:
    return {
        node_id: node.runtime.attempt_number
        for node_id, node in projection.nodes.items()
        if node.runtime.attempt_number is not None
    }


def runtime_retry_counts_view(projection: GraphProjection) -> dict[str, int]:
    """Return canonical accepted runtime-retry event counts by node."""
    return {
        node_id: node.scheduling.runtime_retry_count
        for node_id, node in projection.nodes.items()
        if node.scheduling.runtime_retry_count > 0
    }


def runtime_retry_is_allowed(current_retry_count: int, retry_limit: int) -> bool:
    """Return whether another runtime recovery retry fits its graph-owned budget."""
    if current_retry_count < 0:
        raise ValueError("current_retry_count must be non-negative")
    if retry_limit < 1:
        raise ValueError("retry_limit must be positive")
    return current_retry_count < retry_limit


def attempt_supervision_deadline(
    attempt: ExecutionAttemptValue,
    *,
    staged_watchdog_fallback_seconds: float | None = None,
) -> datetime | None:
    """Return the canonical deadline that can trigger supervision recovery."""
    if attempt.state == "baseline_captured":
        return attempt.execution_deadline_at
    if attempt.state == "submission_staged":
        if attempt.staged_watchdog_deadline_at is not None:
            return attempt.staged_watchdog_deadline_at
        if attempt.staged_at is not None and staged_watchdog_fallback_seconds is not None:
            return attempt.staged_at + timedelta(seconds=staged_watchdog_fallback_seconds)
    return None


def attempt_supervision_deadline_expired(
    attempt: ExecutionAttemptValue,
    now: datetime,
    *,
    staged_watchdog_fallback_seconds: float | None = None,
) -> bool:
    """Pure deadline eligibility for pre-submit budget or staged watchdog recovery."""
    deadline = attempt_supervision_deadline(
        attempt,
        staged_watchdog_fallback_seconds=staged_watchdog_fallback_seconds,
    )
    return deadline is not None and _deadline_has_expired(deadline, now)


def _deadline_has_expired(deadline: datetime, now: datetime) -> bool:
    if deadline.tzinfo is None and now.tzinfo is not None:
        deadline = deadline.replace(tzinfo=now.tzinfo)
    elif deadline.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=deadline.tzinfo)
    return now >= deadline


def earliest_overdue_execution_id(
    deadlines: Mapping[str, datetime],
    now: datetime,
) -> str | None:
    """Select the execution with the earliest expired canonical deadline."""
    overdue = {
        execution_id: deadline
        for execution_id, deadline in deadlines.items()
        if _deadline_has_expired(deadline, now)
    }
    return min(
        overdue,
        key=lambda execution_id: (overdue[execution_id], execution_id),
        default=None,
    )


def node_max_attempts_view(projection: GraphProjection) -> dict[str, int]:
    from orchestrator.graph.retry_policy import effective_node_max_attempts

    return {
        node_id: effective
        for node_id, node in projection.nodes.items()
        if (effective := effective_node_max_attempts(node.spec.kind, node.spec.max_attempts))
        is not None
    }


def node_command_definitions_view(
    projection: GraphProjection,
) -> dict[str, CommandDefinitionProjection]:
    return {
        node_id: _command_definition_value(node.spec.command_definition.value)
        for node_id, node in projection.nodes.items()
        if node.spec.command_definition is not None
    }


def node_payload_view(projection: GraphProjection, node_id: str) -> dict[str, Any] | None:
    """Return the durable scheduler payload for one projected node."""
    node = projection.nodes.get(node_id)
    if node is None:
        return None
    payload = thaw_json(node.spec.dispatch_payload)
    if not isinstance(payload, dict):
        payload = {}
    stable = node.spec.model_dump(mode="json", exclude_none=True)
    stable.pop("dispatch_payload", None)
    stable.pop("creation_position", None)
    payload.update(stable)
    runtime = node.runtime.model_dump(
        mode="json", exclude_none=True, exclude={"work_started_position", "previous_work_position"}
    )
    payload.update(runtime)
    command_definition = payload.get("command_definition")
    if isinstance(command_definition, dict) and "value" in command_definition:
        payload["command_definition"] = command_definition["value"]
    return payload


def requirements_for_node_view(projection: GraphProjection, node_id: str) -> list[str]:
    """Return current bound requirement text without replaying creation events."""
    record_ids: list[str] = []
    bindings = projection.topology.input_bindings.get(node_id, FrozenMap())
    for port in projection.topology.input_binding_port_order.get(node_id, ()):
        if not port.startswith("requirement_"):
            continue
        binding = bindings.get(port)
        if binding is not None:
            record_ids.extend(binding.record_ids)
    requirements: list[str] = []
    for record_id in record_ids:
        record = projection.records.by_id.get(record_id)
        if not isinstance(record, RequirementRecord):
            continue
        requirements.append(f"{record.value.id}: {record.value.text}")
    return requirements


def routine_snapshot_dynamic_feature_view(
    projection: GraphProjection,
) -> dict[str, Any] | None:
    """Return a thawed copy of the latest routine's dynamic feature inputs."""
    latest = projection.planning.latest_routine_snapshot
    record = projection.records.by_id.get(latest.record_id) if latest is not None else None
    if not isinstance(record, RoutineSnapshotRecord):
        return None
    dynamic_feature = record.value.dynamic_feature
    if dynamic_feature is None:
        return None
    thawed = thaw_json(dynamic_feature)
    return cast(dict[str, Any], thawed) if isinstance(thawed, dict) else None


def routine_snapshot_task_units_enabled(projection: GraphProjection) -> bool:
    """Read run mode, including units already declared by older compilers."""
    latest = projection.planning.latest_routine_snapshot
    record = projection.records.by_id.get(latest.record_id) if latest is not None else None
    if isinstance(record, RoutineSnapshotRecord) and record.value.task_units is not None:
        return record.value.task_units
    return bool(task_units_view(projection))


def planner_freshness_packet_view(projection: GraphProjection) -> dict[str, Any]:
    """Return planner requirement freshness directly from the runtime projection."""
    facts = requirement_freshness_facts_from_projection(projection)
    return {
        "requirement_freshness": facts,
        "unsupported_requirement_ids": [
            fact["requirement_id"] for fact in facts if fact["unsupported"]
        ],
        "stale_support_ids": [
            support_id for fact in facts for support_id in fact["stale_support_ids"]
        ],
        "authority_required_requirement_ids": [
            fact["requirement_id"] for fact in facts if fact["requires_authority"]
        ],
    }


def planner_patch_facts_view(
    projection: GraphProjection, node_id: str
) -> dict[str, list[dict[str, Any]]]:
    """Return open proposals and durable patch decisions for one planner."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for decision in projection.planning.patch_decisions_by_id.values():
        if decision.proposed_by_node_id != node_id:
            continue
        entry = {
            "patch_id": decision.patch_id,
            "base_graph_position": decision.base_graph_position,
            "position": decision.position,
        }
        if decision.status == "accepted":
            accepted.append(entry)
        else:
            if decision.reason is not None:
                entry["reason"] = decision.reason
            if decision.base_graph_position is None:
                entry.pop("base_graph_position")
            rejected.append(entry)

    open_proposals: list[dict[str, Any]] = []
    for record in projection.records.by_id.values():
        if not isinstance(record, GraphPatchProposalRecord):
            continue
        proposal = record.value
        if proposal.proposed_by_node_id != node_id:
            continue
        if proposal.patch_id in projection.governance.resolved_patch_ids:
            continue
        open_proposals.append(
            {
                "patch_id": proposal.patch_id,
                "base_graph_position": proposal.base_graph_position,
                "rationale": proposal.rationale,
            }
        )

    def patch_key(item: dict[str, Any]) -> str:
        return str(item.get("patch_id", ""))

    return {
        "open_proposals": sorted(open_proposals, key=patch_key),
        "accepted_patches": sorted(accepted, key=patch_key),
        "patch_rejections": sorted(rejected, key=patch_key),
    }


def planner_patch_decisions_by_id_view(
    projection: GraphProjection,
) -> dict[str, PlannerPatchDecisionValue]:
    """Return durable patch decisions used to reconcile lost acknowledgements."""

    return dict(projection.planning.patch_decisions_by_id)


def pattern_library_view(projection: GraphProjection) -> dict[str, dict[str, dict[str, Any]]]:
    """Derive learned path classifications from projected file-state records."""
    paths: dict[str, dict[str, Any]] = {}
    patterns: dict[str, dict[str, Any]] = {}
    for record_id, record in file_state_records_view(projection).items():
        for entry in record.paths:
            if (
                entry.source not in {"untracked", "ignored"}
                or entry.classification in {None, "secret"}
                or not (entry.matched_rule or "").startswith("gatekeeper:")
            ):
                continue
            path = entry.path
            pattern = _derived_gatekeeper_pattern(path)
            value = {
                "classification": entry.classification,
                "source_record_ids": [record_id],
                "source_kinds": ["untracked", "ignored"],
            }
            paths[path] = {"path": path, **value}
            patterns[pattern] = {"pattern": pattern, **value}
    return {
        "patterns": {key: patterns[key] for key in sorted(patterns)},
        "paths": {key: paths[key] for key in sorted(paths)},
    }


def _derived_gatekeeper_pattern(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    if "/" not in path or "." not in name or name.startswith("."):
        return path
    directory = path.rsplit("/", 1)[0]
    extension = name.rsplit(".", 1)[-1]
    return f"{directory}/*.{extension}"


def node_creation_positions_view(projection: GraphProjection) -> dict[str, int]:
    return {node_id: node.spec.creation_position for node_id, node in projection.nodes.items()}


def lease_grant_positions_view(projection: GraphProjection) -> dict[str, int]:
    """Expose accepted lease chronology without exposing grouped storage."""
    return {
        lease_id: lease.grant_position
        for lease_id, lease in projection.execution.leases.items()
        if lease.grant_position is not None
    }


def node_cache_authority_hash(projection: GraphProjection, node_id: str) -> str | None:
    node = projection.nodes.get(node_id)
    return node.spec.cache_authority_hash if node is not None else None


def node_gate_decisions_view(projection: GraphProjection) -> dict[str, bool]:
    return dict(projection.governance.node_gate_decisions)


def node_failed_candidates_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.runtime.failed_candidate_id
        for node_id, node in projection.nodes.items()
        if node.runtime.failed_candidate_id is not None
    }


def node_pending_appeals_view(projection: GraphProjection) -> dict[str, bool]:
    return dict(projection.governance.pending_appeals_by_node)


def node_preconditions_view(projection: GraphProjection) -> dict[str, list[str]]:
    return {node_id: list(node.spec.preconditions) for node_id, node in projection.nodes.items()}


def node_kinds_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.spec.kind
        for node_id, node in projection.nodes.items()
        if node.spec.kind is not None
    }


def node_resource_claims_view(
    projection: GraphProjection,
) -> dict[str, list[ResourceClaimProjection]]:
    return {
        node_id: [
            ResourceClaimProjection.model_validate(claim.model_dump(mode="json"))
            for claim in node.spec.resource_claims
        ]
        for node_id, node in projection.nodes.items()
    }


def node_roles_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.spec.role
        for node_id, node in projection.nodes.items()
        if node.spec.role is not None
    }


def node_states_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.runtime.state
        for node_id, node in projection.nodes.items()
        if node.runtime.state is not None
    }


def node_task_regions_view(projection: GraphProjection) -> dict[str, str]:
    return {
        node_id: node.spec.task_region_id
        for node_id, node in projection.nodes.items()
        if node.spec.task_region_id is not None
    }


def task_context_sources_view(
    projection: GraphProjection, task_region_id: str
) -> list[dict[str, Any]]:
    """The routine `context_from` sources a compiled task declared, in routine order.

    Each entry is the source's routine config (`artifact`, `as`, `required`,
    `section`, `max_tokens`, ...), read from the context-source node that feeds
    the task's entry node. The node's payload identifies it: the stored
    projection does not keep an edge's `purpose`.
    """
    regions = node_task_regions_view(projection)
    ordered: list[tuple[int, str, dict[str, Any]]] = []
    for edge in edges_view(projection).values():
        if regions.get(edge.to_node_id) != task_region_id:
            continue
        payload = node_payload_view(projection, edge.from_node_id) or {}
        source = payload.get("context_source")
        if payload.get("role") != "context_source" or not isinstance(source, dict):
            continue
        index = edge.to_port.removeprefix("context_")
        ordered.append(
            (
                int(index) if index.isdigit() else len(ordered),
                edge.from_node_id,
                dict(cast(dict[str, Any], source)),
            )
        )
    return [source for _, _, source in sorted(ordered, key=lambda item: (item[0], item[1]))]


def node_base_snapshot_selections_view(
    projection: GraphProjection,
) -> dict[str, dict[str, str | None]]:
    """Return each node's declared semantic snapshot selection contract."""
    return {
        node_id: {
            "selection": node.spec.base_snapshot_selection,
            "region_id": node.spec.base_snapshot_region_id,
            "candidate_id": node.spec.base_snapshot_candidate_id,
        }
        for node_id, node in projection.nodes.items()
        if node.spec.base_snapshot_selection is not None
    }


def output_records_by_node_port_view(
    projection: GraphProjection,
) -> dict[str, dict[str, list[AcceptedOutputRecordPayload]]]:
    return {
        node_id: {
            port: [
                _accepted_output_record(projection, record_id)
                for record_id in record_ids
                if projection.records.by_id[record_id].record_type != "file_state"
            ]
            for port, record_ids in ports.items()
        }
        for node_id, ports in projection.records.ids_by_node_port.items()
    }


def _accepted_output_record(
    projection: GraphProjection, record_id: str
) -> AcceptedOutputRecordPayload:
    record = projection.records.by_id[record_id]
    if isinstance(record, FileStateRecord):
        return record.model_copy(update={"acceptance_identity": None})
    return record


def passed_verification_candidate_ids_view(projection: GraphProjection) -> list[str]:
    return list(projection.verification.passed_candidate_ids)


def passed_verification_results_by_record_id_view(
    projection: GraphProjection,
) -> dict[str, VerificationResultProjection]:
    return {
        record_id: VerificationResultProjection.model_validate(result.model_dump(mode="json"))
        for record_id, result in projection.verification.passed_results_by_record_id.items()
    }


def planner_generations_view(projection: GraphProjection) -> dict[str, int]:
    return dict(projection.planning.generation_by_node)


def planner_session_carryovers_view(projection: GraphProjection) -> dict[str, str | None]:
    return {
        session_id: session.carryover_record_id
        for session_id, session in projection.planning.sessions.items()
    }


def planner_sessions_view(projection: GraphProjection) -> dict[str, str]:
    return dict(projection.planning.session_id_by_node)


def ready_nodes_view(projection: GraphProjection) -> list[str]:
    return list(projection.scheduling.ready_node_ids)


def recorded_node_usage_keys_view(projection: GraphProjection) -> dict[str, bool]:
    return dict(projection.usage.recorded_keys)


class UsageMetricsView(TypedDict):
    tokens_by_node: dict[str, int]
    tokens_by_node_kind: dict[str, int]
    latency_ms_by_node_kind: dict[str, int]
    execution_count_by_node_kind: dict[str, int]
    action_count_by_node_kind: dict[str, int]


def usage_metrics_view(projection: GraphProjection) -> UsageMetricsView:
    """Return the public, carrier-owned graph usage aggregates.

    Reliable-plan evaluation consumes this query rather than reaching into the
    grouped projection.  The values are additive carrier facts; callers decide
    how to label or compare an evaluation arm.
    """
    usage = projection.usage
    return {
        "tokens_by_node": dict(usage.tokens_by_node),
        "tokens_by_node_kind": dict(usage.tokens_by_node_kind),
        "latency_ms_by_node_kind": dict(usage.latency_ms_by_node_kind),
        "execution_count_by_node_kind": dict(usage.execution_count_by_node_kind),
        "action_count_by_node_kind": dict(usage.action_count_by_node_kind),
    }


def recovery_nodes_by_record_id_view(
    projection: GraphProjection,
) -> dict[str, list[RecoveryNodeIndexEntry]]:
    return {
        record_id: [
            RecoveryNodeIndexEntry.model_validate(entry.model_dump(mode="json"))
            for entry in entries
        ]
        for record_id, entries in projection.verification.recovery_nodes_by_record_id.items()
    }


def retry_not_before_by_node_view(projection: GraphProjection) -> dict[str, str | None]:
    return {
        node_id: node.scheduling.retry_not_before
        for node_id, node in projection.nodes.items()
        if node.scheduling.retry_not_before is not None
    }


def recovery_blockers_by_node_view(projection: GraphProjection) -> dict[str, str]:
    """Return durable recovery-required blockers keyed by executable node."""
    return {
        node_id: node.scheduling.recovery_blocker_record_id
        for node_id, node in projection.nodes.items()
        if node.scheduling.recovery_blocker_record_id is not None
    }


def task_candidates_view(
    projection: GraphProjection,
) -> dict[str, list[CandidateProjection]]:
    return {
        task_id: [
            CandidateProjection.model_validate(candidate.model_dump(mode="json"))
            for candidate in task.candidates
        ]
        for task_id, task in projection.tasks.items()
        if task.candidates
    }


def task_states_view(projection: GraphProjection) -> dict[str, str]:
    return {
        task_id: task.state for task_id, task in projection.tasks.items() if task.state is not None
    }


def task_region_snapshot_authority_view(
    projection: GraphProjection,
) -> dict[str, TaskRegionSnapshotAuthorityProjection]:
    """Return immutable accepted/current/rejected filesystem authority by region."""
    output: dict[str, TaskRegionSnapshotAuthorityProjection] = {}
    for task_region_id, task in projection.tasks.items():
        accepted = (
            RegionSnapshotProjection.model_validate(task.accepted_snapshot.model_dump(mode="json"))
            if task.accepted_snapshot is not None
            else None
        )
        current = (
            RegionSnapshotProjection.model_validate(
                task.current_candidate_snapshot.model_dump(mode="json")
            )
            if task.current_candidate_snapshot is not None
            else None
        )
        output[task_region_id] = TaskRegionSnapshotAuthorityProjection(
            task_region_id=task_region_id,
            accepted_snapshot=accepted,
            current_candidate_snapshot=current,
            rejected_snapshots=[
                RegionSnapshotProjection.model_validate(item.model_dump(mode="json"))
                for item in task.rejected_snapshots
            ],
        )
    return output


def latest_accepted_snapshot_id(projection: GraphProjection) -> str | None:
    """Return the most recently accepted region snapshot across the graph."""
    accepted = [
        item.accepted_snapshot
        for item in task_region_snapshot_authority_view(projection).values()
        if item.accepted_snapshot is not None
    ]
    if not accepted:
        return None
    latest = max(accepted, key=lambda item: (item.position, item.candidate_id))
    return latest.snapshot_id


def verifier_verdicts_view(
    projection: GraphProjection,
) -> dict[str, VerifierVerdictProjection]:
    return {
        value.candidate_id: VerifierVerdictProjection.model_validate(value.model_dump(mode="json"))
        for value in projection.verification.verdicts_by_node.values()
    }


def resource_claims_for_node(
    projection: GraphProjection,
    node_id: str,
) -> tuple[ResourceClaimProjection, ...]:
    """Return a node's resource claims without exposing mutable projection storage."""
    node = projection.nodes.get(node_id)
    if node is None:
        return ()
    return tuple(
        ResourceClaimProjection.model_validate(claim.model_dump(mode="json"))
        for claim in node.spec.resource_claims
    )


def _command_definition_value(value: FrozenMap[str, FrozenJsonValue]) -> dict[str, JsonValue]:
    """Unwrap the frozen command-definition envelope into its public mapping."""
    definition = thaw_json(value)
    while isinstance(definition, dict) and set(definition) == {"value"}:
        definition = definition["value"]
    if not isinstance(definition, dict):
        raise ValueError("command definition must decode to a JSON object")
    return definition


def _graph_record_summary(summary: GraphRecordSummaryProjection) -> GraphRecordSummary:
    """Return the exact public TypedDict shape without exposing frozen storage."""
    view: GraphRecordSummary = {}
    if summary.record_id is not None:
        view["record_id"] = summary.record_id
    if summary.record_type is not None:
        view["record_type"] = summary.record_type
    if summary.record_kind is not None:
        view["record_kind"] = summary.record_kind
    if summary.schema_ is not None:
        view["schema"] = summary.schema_
    if summary.producer_node_id is not None:
        view["producer_node_id"] = summary.producer_node_id
    if summary.producer_port is not None:
        view["producer_port"] = summary.producer_port
    if summary.position is not None:
        view["position"] = summary.position
    return view


def lease_by_id(projection: GraphProjection, lease_id: str) -> LeaseProjection | None:
    """Return an independent lease copy, if it exists."""
    lease = projection.execution.leases.get(lease_id)
    return (
        LeaseProjection.model_validate(lease.model_dump(mode="json", exclude={"grant_position"}))
        if lease is not None
        else None
    )


def run_state(projection: GraphProjection) -> str | None:
    """Return the current lifecycle state, or ``None`` before its first event."""
    return projection.lifecycle.run_state


def lifecycle_intervention_history_view(
    projection: GraphProjection,
) -> LifecycleInterventionHistory | None:
    """Return complete retained transition counts, or unknown historical coverage."""
    return projection.lifecycle.intervention_history


class GovernanceHistoryView(BaseModel):
    """Immutable retained human-decision identities, distinct from active indexes."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    clarifications_by_id: FrozenMap[str, ClarificationValue]
    approval_decisions_by_id: FrozenMap[str, ApprovalDecisionValue]
    authority_decisions_by_id: FrozenMap[str, AuthorityDecisionValue]
    oversight_decisions_by_id: FrozenMap[str, OversightDecisionValue]


def governance_history_view(projection: GraphProjection) -> GovernanceHistoryView:
    """Expose retained immutable decisions without exposing physical storage access."""
    governance = projection.governance
    return GovernanceHistoryView(
        clarifications_by_id=governance.clarifications_by_id,
        approval_decisions_by_id=governance.approval_decisions_by_id,
        authority_decisions_by_id=governance.authority_decisions_by_id,
        oversight_decisions_by_id=governance.oversight_decisions_by_id,
    )


def completion_decision_passed(projection: GraphProjection) -> bool:
    """Return whether the latest lifecycle completion decision passed."""
    return projection.lifecycle.completion_decision_passed


def planner_generation_budget(projection: GraphProjection) -> int:
    """Return the configured planner generation budget."""
    return projection.planning.generation_budget


def latest_routine_snapshot_record(
    projection: GraphProjection,
) -> LatestRoutineSnapshotRecord | None:
    """Return an independent latest routine snapshot record, if present."""
    record = projection.planning.latest_routine_snapshot
    return (
        LatestRoutineSnapshotRecord.model_validate(record.model_dump(mode="json"))
        if record is not None
        else None
    )


def cache_authority_binding(projection: GraphProjection) -> CacheAuthorityBinding:
    """Return the verified snapshot-owned cache authority, or frozen legacy V1.

    Snapshot values are the only full policy owner.  The preimage and digest are
    checked here rather than trusting a caller-supplied policy or command context.
    """
    record = projection.records.by_id.get("routine-snapshot-record")
    has_carrier = has_cache_authority_carrier(
        any(node.spec.cache_authority_hash is not None for node in projection.nodes.values()),
        (lease.cache_authority_hash for lease in projection.execution.leases.values()),
    )
    if record is None:
        if has_carrier:
            raise ValueError("routine snapshot graph requires canonical routine-snapshot-record")
        policy = LEGACY_CACHE_AUTHORITY_V1
        return CacheAuthorityBinding(
            policy=policy,
            preimage=canonicalize_cache_authority(policy),
            hash=cache_authority_hash(policy),
        )
    if not isinstance(record, RoutineSnapshotRecord):
        raise ValueError("routine-snapshot-record must be a routine snapshot record")
    value = getattr(record, "value")
    preimage = getattr(value, "cache_authority_preimage", None)
    digest = getattr(value, "cache_authority_hash", None)
    version = getattr(value, "cache_authority_version", None)
    absent = version is None and preimage is None and digest is None
    present = isinstance(version, str) and isinstance(preimage, str) and isinstance(digest, str)
    if absent:
        if has_carrier:
            raise ValueError("routine snapshot cache authority is mixed with authority carriers")
        policy = LEGACY_CACHE_AUTHORITY_V1
        return CacheAuthorityBinding(
            policy=policy,
            preimage=canonicalize_cache_authority(policy),
            hash=cache_authority_hash(policy),
        )
    if not present or version != POLICY_VERSION:
        raise ValueError("routine snapshot cache authority format is malformed or unknown")
    if not isinstance(preimage, str) or not isinstance(digest, str):
        raise ValueError("routine snapshot cache authority values must be strings")
    try:
        policy = CacheAuthorityPolicy.model_validate_json(preimage)
    except ValueError as exc:
        raise ValueError("routine snapshot has invalid cache authority preimage") from exc
    if canonicalize_cache_authority(policy) != preimage or cache_authority_hash(policy) != digest:
        raise ValueError("routine snapshot cache authority hash verification failed")
    return CacheAuthorityBinding(policy=policy, preimage=preimage, hash=digest)


def cache_authority_is_new_format(projection: GraphProjection) -> bool:
    record = projection.records.by_id.get("routine-snapshot-record")
    return bool(
        record is not None
        and getattr(getattr(record, "value", None), "cache_authority_version", None)
    )


class TaskVerificationAuthority(BaseModel):
    """Exact current candidate and semantic verification owner for bounded serving."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    candidate_id: str | None = None
    candidate_position: int | None = None
    candidate_work_position: int | None = Field(default=None, ge=0, strict=True)
    candidate_node_id: str | None = None
    candidate_record_id: str | None = None
    report_position: int | None = None
    report_id: str | None = None
    node_id: str | None = None
    ambiguous: bool = False


def task_verification_authority_view(
    projection: GraphProjection,
) -> dict[str, TaskVerificationAuthority]:
    reports_by_candidate: dict[str, list[VerificationReportRecord]] = {}
    candidates_by_id: dict[str, list[CandidateRecord | OutputRecord]] = {}
    for record in projection.records.by_id.values():
        if isinstance(record, CandidateRecord | OutputRecord):
            candidates_by_id.setdefault(record.candidate_id or record.record_id, []).append(record)
        if isinstance(record, VerificationReportRecord):
            reports_by_candidate.setdefault(record.candidate_id, []).append(record)
    output: dict[str, TaskVerificationAuthority] = {}
    for region_id, task in projection.tasks.items():
        if not task.candidates:
            output[region_id] = TaskVerificationAuthority()
            continue
        # Receipt order cannot promote an output from an obsolete producing incarnation.
        positioned = [
            candidate
            for candidate in task.candidates
            if candidate.producer_work_position is not None
        ]
        if len(positioned) != len(task.candidates):
            output[region_id] = TaskVerificationAuthority(ambiguous=True)
            continue
        latest_work = max(
            candidate.producer_work_position
            for candidate in positioned
            if candidate.producer_work_position is not None
        )
        position = max(
            candidate.position
            for candidate in positioned
            if candidate.producer_work_position == latest_work
        )
        candidates = {
            candidate.candidate_id
            for candidate in task.candidates
            if candidate.position == position
        }
        if len(candidates) != 1:
            output[region_id] = TaskVerificationAuthority(ambiguous=True)
            continue
        candidate_id = next(iter(candidates))
        candidate_records = candidates_by_id.get(candidate_id, [])
        selected_candidate = next(
            candidate for candidate in task.candidates if candidate.candidate_id == candidate_id
        )
        positioned_candidates = [
            record
            for record in candidate_records
            if record.record_id == selected_candidate.producer_record_id
        ]
        if positioned_candidates:
            candidate_records = positioned_candidates
        candidate_record = candidate_records[0] if len(candidate_records) == 1 else None
        candidate_node_id = (
            candidate_record.producer_node_id if candidate_record is not None else None
        )
        candidate_record_id = candidate_record.record_id if candidate_record is not None else None
        semantic_results = {
            **projection.verification.passed_results_by_record_id,
            **projection.verification.failed_results_by_record_id,
        }
        candidate_identities = {candidate_id, candidate_record_id}
        reports: list[VerificationReportRecord] = []
        ambiguous = candidate_record is None
        possible_reports = {
            record.record_id: record
            for identity in candidate_identities
            if identity is not None
            for record in reports_by_candidate.get(identity, [])
        }
        for record in possible_reports.values():
            result = semantic_results.get(record.record_id)
            if result is not None:
                if (
                    result.candidate_record_id is not None
                    and result.candidate_record_id != candidate_record_id
                ):
                    continue
                if result.candidate_record_id is None or result.position is None:
                    owner = projection.nodes.get(record.producer_node_id)
                    owner_work = (
                        (
                            owner.runtime.work_started_position
                            if owner.runtime.work_started_position is not None
                            else owner.spec.creation_position
                        )
                        if owner is not None
                        else None
                    )
                    if (
                        result.candidate_record_id is None
                        and owner_work is not None
                        and owner_work < latest_work
                    ):
                        # Known obsolete producing work is history; missing current
                        # semantic facts cannot become report-only authority.
                        continue
                    ambiguous = True
                    continue
            else:
                bindings = projection.topology.input_bindings.get(record.producer_node_id, {})
                bound_ids = {
                    record_id
                    for port, binding in bindings.items()
                    if port in {"candidate_under_test", "candidate", "semantic_artifact"}
                    for record_id in binding.record_ids
                }
                if bound_ids and candidate_record_id not in bound_ids:
                    continue
                owner = projection.nodes.get(record.producer_node_id)
                owner_work = (
                    (
                        owner.runtime.work_started_position
                        if owner.runtime.work_started_position is not None
                        else owner.spec.creation_position
                    )
                    if owner is not None
                    else None
                )
                if (
                    owner_work is None
                    or owner_work < latest_work
                    or (
                        len(candidates_by_id.get(candidate_id, [])) != 1
                        and record.candidate_id != candidate_record_id
                    )
                ):
                    continue
            region = record.task_region_id or projection.nodes.get(record.producer_node_id)
            if isinstance(region, str):
                if region != region_id:
                    continue
            elif region is None or region.spec.task_region_id != region_id:
                ambiguous = True
                continue
            reports.append(record)
        verdicts = [
            (node_id, verdict)
            for node_id, verdict in projection.verification.verdicts_by_node.items()
            if verdict.candidate_id in candidate_identities
            and any(
                result.node_id == node_id
                and result.position == verdict.position
                and result.candidate_record_id == candidate_record_id
                for result in semantic_results.values()
            )
        ]
        current = reports
        if verdicts:
            verdict_position = max(verdict.position for _, verdict in verdicts)
            owners = [
                (node_id, verdict)
                for node_id, verdict in verdicts
                if verdict.position == verdict_position
            ]
            if len(owners) != 1:
                ambiguous = True
                current = []
            else:
                node_id, verdict = owners[0]
                results = (
                    projection.verification.passed_results_by_record_id
                    if verdict.verdict == "passed"
                    else projection.verification.failed_results_by_record_id
                )
                record_ids = {
                    result.record_id
                    for result in results.values()
                    if result.node_id == node_id
                    and result.candidate_id in candidate_identities
                    and result.candidate_record_id == candidate_record_id
                    and result.position == verdict.position
                    and result.task_region_id in {None, region_id}
                }
                current = [
                    record
                    for record in reports
                    if record.record_id in record_ids
                    and record.producer_node_id == node_id
                    and record.outcome == verdict.verdict
                ]
                if len(current) > 1:
                    positioned = [
                        record
                        for record in current
                        if record.graph_position is not None
                        and record.graph_position <= verdict.position
                    ]
                    if len(positioned) != len(current):
                        ambiguous = True
                    else:
                        report_position = max(
                            cast(int, record.graph_position) for record in positioned
                        )
                        current = [
                            record
                            for record in positioned
                            if record.graph_position == report_position
                        ]
                if not current:
                    ambiguous = True
        if reports:
            if len(current) == 1 and not ambiguous:
                output[region_id] = TaskVerificationAuthority(
                    candidate_id=candidate_id,
                    candidate_position=position,
                    candidate_work_position=latest_work,
                    candidate_node_id=candidate_node_id,
                    candidate_record_id=candidate_record_id,
                    report_position=current[0].graph_position,
                    report_id=current[0].record_id,
                    node_id=current[0].producer_node_id,
                )
                continue
            ambiguous = True
        output[region_id] = TaskVerificationAuthority(
            candidate_id=candidate_id,
            candidate_position=position,
            candidate_work_position=latest_work,
            candidate_node_id=candidate_node_id,
            candidate_record_id=candidate_record_id,
            ambiguous=ambiguous,
        )
    return output


def candidate_producing_work_positions_view(projection: GraphProjection) -> dict[str, int | None]:
    """Canonical scalar record-incarnation facts for maintained serving writers."""
    candidates = {
        candidate.candidate_id: candidate
        for task in projection.tasks.values()
        for candidate in task.candidates
    }
    return {
        record.record_id: candidates[record.candidate_id or record.record_id].producer_work_position
        for record in projection.records.by_id.values()
        if isinstance(record, CandidateRecord | OutputRecord)
        and (record.candidate_id or record.record_id) in candidates
        and (
            record.record_id
            == candidates[record.candidate_id or record.record_id].producer_record_id
        )
    }


class TaskUnitFacts(BaseModel):
    """Read-only facts a command needs to decide a task unit's outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    unit_id: str
    unit: TaskUnitValue
    member_states: Mapping[str, str | None]
    task_state: str | None
    latest_candidate_id: str | None
    latest_candidate_record_id: str | None
    latest_candidate_incomplete: bool
    current_candidate_snapshot_id: str | None
    failing_record_ids: tuple[str, ...]
    worker_attempt_number: int | None
    worker_authority_payload: Mapping[str, Any]
    # The escalation planner's state and its plan, once it delivered one:
    # (action, reason, record_id).
    escalation_state: str | None = None
    escalation_plan: tuple[str, str | None, str] | None = None


def _failed_report_ids(
    projection: GraphProjection,
    unit: TaskUnitValue,
    candidate_id: str,
    candidate_record_id: str,
    *,
    before: int | None = None,
) -> list[str]:
    """Use the same candidate identity at revision opening and on later reads."""
    return sorted(
        record_id
        for record_id, result in projection.verification.failed_results_by_record_id.items()
        if result.node_id in unit.evaluator_node_ids
        and (before is None or result.position is None or result.position < before)
        and (
            result.candidate_record_id == candidate_record_id
            if result.candidate_record_id is not None
            else result.candidate_id in {candidate_id, candidate_record_id}
        )
    )


def task_units_view(projection: GraphProjection) -> dict[str, TaskUnitFacts]:
    """Return every declared task unit with its members' states and its evaluations.

    Failing records are those that judged the unit's current candidate and did
    not pass: failed verification reports from evaluator verifiers, and
    non-passing check results that cite the candidate.
    """
    output: dict[str, TaskUnitFacts] = {}
    for unit_id, task in sorted(projection.tasks.items()):
        unit = task.unit
        if unit is None:
            continue
        candidate_id = unit.current_candidate_id
        member_states = {
            node_id: (
                projection.nodes[node_id].runtime.state if node_id in projection.nodes else None
            )
            for node_id in unit.member_node_ids
        }
        latest = (
            max(
                task.candidates,
                key=lambda candidate: (
                    candidate.producer_work_position
                    if candidate.producer_work_position is not None
                    else candidate.attempt_number,
                    candidate.position,
                ),
            )
            if task.candidates
            else None
        )
        latest_record_id = (
            (latest.producer_record_id or latest.candidate_id) if latest is not None else None
        )
        failing = (
            _failed_report_ids(projection, unit, candidate_id, latest_record_id)
            if latest is not None
            and latest.candidate_id == candidate_id
            and latest_record_id is not None
            else []
        )
        for node_id in unit.evaluator_node_ids:
            check = projection.verification.check_results_by_node.get(node_id)
            if (
                check is not None
                and check.record_id is not None
                and check.status not in {"passed", "pass", "ok"}
                and latest is not None
                and latest.candidate_id == candidate_id
                and latest_record_id in check.candidate_record_ids
            ):
                failing.append(check.record_id)
        snapshot = task.current_candidate_snapshot
        latest_record = (
            projection.records.by_id.get(latest_record_id) if latest_record_id is not None else None
        )
        worker = projection.nodes.get(unit.worker_node_id)
        worker_authority_payload: dict[str, Any] = (
            {
                "authority": (
                    worker.spec.authority.model_dump(mode="json")
                    if worker.spec.authority is not None
                    else None
                ),
                "resource_claims": [
                    claim.model_dump(mode="json") for claim in worker.spec.resource_claims
                ],
                "allowed_actions": list(worker.spec.allowed_actions),
                "preconditions": list(worker.spec.preconditions),
            }
            if worker is not None
            else {}
        )
        output[unit_id] = TaskUnitFacts(
            unit_id=unit_id,
            unit=unit,
            member_states=member_states,
            task_state=task.state,
            latest_candidate_id=latest.candidate_id if latest is not None else None,
            latest_candidate_record_id=latest_record_id,
            latest_candidate_incomplete=(
                isinstance(latest_record, CandidateRecord)
                and latest_record.value.status == "incomplete"
            ),
            current_candidate_snapshot_id=(
                snapshot.snapshot_id
                if snapshot is not None and snapshot.candidate_id == candidate_id
                else None
            ),
            failing_record_ids=tuple(failing),
            worker_attempt_number=(worker.runtime.attempt_number if worker is not None else None),
            worker_authority_payload=worker_authority_payload,
            escalation_state=(
                projection.nodes[unit.escalation_node_id].runtime.state
                if unit.escalation_node_id is not None
                and unit.escalation_node_id in projection.nodes
                else None
            ),
            escalation_plan=_escalation_plan(projection, unit.escalation_node_id),
        )
    return output


def _escalation_plan(
    projection: GraphProjection, node_id: str | None
) -> tuple[str, str | None, str] | None:
    if node_id is None:
        return None
    plans = [
        record
        for record in projection.records.by_id.values()
        if isinstance(record, RecoveryPlanRecord) and record.producer_node_id == node_id
    ]
    if not plans:
        return None
    plan = plans[-1]
    return plan.value.action, plan.value.reason, plan.record_id


def task_unit_member_ids_view(projection: GraphProjection) -> dict[str, str]:
    """Map each member of an undecided task unit to its unit id."""
    return {
        node_id: unit_id
        for unit_id, task in projection.tasks.items()
        if task.unit is not None and task.unit.status != "closed"
        for node_id in task.unit.member_node_ids
    }


class TaskRevisionFeedback(BaseModel):
    """The evaluations that reopened a unit, for its members' next prompts.

    Only the latest revision's source records are carried: revision N+1 answers
    the judgement on candidate N. `current_revision_execution_ids` names the
    member's executions leased since the revision opened, so crash feedback
    from an earlier revision is never presented as this revision's failure.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    unit_id: str
    worker_node_id: str
    revision: int
    revision_budget: int
    reason: str
    base_candidate_id: str
    current_candidate_id: str
    opened_position: int
    current_revision_execution_ids: frozenset[str]
    verifier_assessments: tuple[RevisionAssessment, ...]
    check_results: tuple[CheckResultRecord, ...]
    incomplete_candidates: tuple[CandidateRecord, ...] = ()
    # Changed paths of the incomplete candidate, excluding tool caches, in
    # inventory order. The prompt bounds how many it shows.
    incomplete_changed_paths: tuple[str, ...] = ()
    # Guidance granted with extra revisions, oldest first.
    guidance: tuple[str, ...] = ()

    @property
    def verification_reports(self) -> tuple[VerificationReportRecord, ...]:
        return tuple(item.report for item in self.verifier_assessments)


def _revision_assessment(
    projection: GraphProjection, report: VerificationReportRecord
) -> RevisionAssessment:
    check_producers: dict[str, tuple[str, ...]] = {}
    for edge in projection.topology.edges.values():
        if (
            edge.to_node_id == report.producer_node_id
            and edge.from_port == "check_result"
            and edge.required
        ):
            check_producers[edge.to_port] = (
                *check_producers.get(edge.to_port, ()),
                edge.from_node_id,
            )
    return revision_assessment(
        report,
        node_payload_view(projection, report.producer_node_id) or {},
        lambda record_id: output_record_payload_view(projection, record_id),
        check_producers,
    )


def task_revision_feedback_view(
    projection: GraphProjection, node_id: str, *, revision: int | None = None
) -> TaskRevisionFeedback | None:
    """Validate a specific revision's original sources, defaulting to the current one."""
    for unit_id, task in sorted(projection.tasks.items()):
        unit = task.unit
        if unit is None or node_id not in unit.member_node_ids or not unit.revisions:
            continue
        number = unit.revision if revision is None else revision
        if not 2 <= number <= len(unit.revisions) + 1:
            return None
        latest = unit.revisions[number - 2]
        end = unit.revisions[number - 1].position if number < unit.revision else None
        base_record_id = next(
            (
                candidate.producer_record_id or candidate.candidate_id
                for candidate in task.candidates
                if candidate.candidate_id == latest.base_candidate_id
            ),
            None,
        )
        assessments: list[RevisionAssessment] = []
        check_results: list[CheckResultRecord] = []
        incomplete_candidates: list[CandidateRecord] = []
        for record_id in latest.source_record_ids:
            record = projection.records.by_id.get(record_id)
            if (
                record is not None
                and record.graph_position is not None
                and record.graph_position >= latest.position
            ):
                raise RevisionEvidenceError(f"revision source {record_id!r} postdates the revision")
            if isinstance(record, VerificationReportRecord):
                if (
                    record.producer_node_id not in unit.evaluator_node_ids
                    or record.outcome != "failed"
                ):
                    raise RevisionEvidenceError(f"unrelated revision report {record_id!r}")
                if record.value.judgment_artifact_record_id is not None:
                    candidate = projection.records.by_id.get(record.candidate_id)
                    if (
                        not isinstance(candidate, CandidateRecord)
                        or candidate.candidate_id != latest.base_candidate_id
                        or candidate.producer_node_id != unit.worker_node_id
                    ):
                        raise RevisionEvidenceError(
                            f"report {record_id!r} targets invalid candidate {record.candidate_id!r}"
                        )
                assessments.append(_revision_assessment(projection, record))
            elif isinstance(record, CheckResultRecord):
                if (
                    record.producer_node_id not in unit.evaluator_node_ids
                    or record.value.status == "passed"
                    or base_record_id is None
                    or base_record_id
                    not in (record.candidate_record_ids or record.value.candidate_record_ids)
                ):
                    raise RevisionEvidenceError(f"unrelated revision check {record_id!r}")
                check_results.append(record)
            elif isinstance(record, CandidateRecord) and record.value.status == "incomplete":
                incomplete_candidates.append(record)
            elif not isinstance(record, RecoveryPlanRecord):
                raise RevisionEvidenceError(f"missing or invalid revision source {record_id!r}")
        if latest.reason == "failed_evaluation" and not (assessments or check_results):
            raise RevisionEvidenceError(f"missing failed evaluation for task unit {unit_id!r}")
        if base_record_id is not None:
            for report_id in _failed_report_ids(
                projection, unit, latest.base_candidate_id, base_record_id, before=latest.position
            ):
                if report_id not in latest.source_record_ids:
                    raise RevisionEvidenceError(f"missing revision report {report_id!r}")
        incomplete_ids = {record.candidate_id for record in incomplete_candidates}
        changed_paths = tuple(
            entry.path
            for candidate in task.candidates
            if candidate.candidate_id in incomplete_ids
            for file_state_id in candidate.file_state_record_ids
            if isinstance(
                (file_state := projection.records.by_id.get(file_state_id)), FileStateRecord
            )
            for entry in file_state.paths
            if entry.classification != "tool_cache"
        )
        return TaskRevisionFeedback(
            unit_id=unit_id,
            worker_node_id=unit.worker_node_id,
            revision=latest.revision,
            revision_budget=unit.revision_budget,
            reason=latest.reason,
            base_candidate_id=latest.base_candidate_id,
            current_candidate_id=latest.candidate_id,
            opened_position=latest.position,
            current_revision_execution_ids=frozenset(
                lease.execution_id
                for lease in projection.execution.leases.values()
                if lease.node_id == node_id
                and lease.execution_id is not None
                and lease.grant_position is not None
                and lease.grant_position > latest.position
                and (end is None or lease.grant_position < end)
            ),
            verifier_assessments=tuple(assessments),
            check_results=tuple(check_results),
            incomplete_candidates=tuple(incomplete_candidates),
            incomplete_changed_paths=changed_paths,
            guidance=tuple(
                directive.guidance
                for directive in unit.directives
                if directive.guidance and (end is None or directive.position < end)
            ),
        )
    return None


def task_unit_worker_candidate_view(
    projection: GraphProjection, node_id: str
) -> tuple[str, int] | None:
    """Return the candidate id and revision a unit worker must deliver next."""
    for task in projection.tasks.values():
        unit = task.unit
        if unit is not None and unit.worker_node_id == node_id:
            return unit.current_candidate_id, unit.revision
    return None


def task_builder_checkpoint_view(
    projection: GraphProjection, node_id: str
) -> TaskBuilderCheckpointValue | None:
    """Return the worker's latest checkpoint in its current review revision."""
    node = projection.nodes.get(node_id)
    task = projection.tasks.get(node.spec.task_region_id or "") if node is not None else None
    unit = task.unit if task is not None else None
    if unit is None or unit.worker_node_id != node_id or not unit.builder_checkpoints:
        return None
    checkpoint = unit.builder_checkpoints[-1]
    return checkpoint if checkpoint.revision == unit.revision else None


def paused_task_builders_view(projection: GraphProjection) -> dict[str, TaskBuilderCheckpointValue]:
    return {
        node_id: checkpoint
        for node_id, node in projection.nodes.items()
        if node.runtime.state == "suspended"
        and (checkpoint := task_builder_checkpoint_view(projection, node_id)) is not None
        and checkpoint.paused
    }


def task_builder_workspace_owners_view(projection: GraphProjection) -> frozenset[str]:
    """Keep other writers out of a shared worktree that holds an unfinished build."""
    return frozenset(
        node_id
        for node_id, node in projection.nodes.items()
        if node.spec.kind == "worker"
        and node.runtime.state in {"planned", "ready", "leased", "running", "blocked", "suspended"}
        and task_builder_checkpoint_view(projection, node_id) is not None
    )


def boundary_manifest_hashes_view(projection: GraphProjection) -> frozenset[str]:
    """Return the entries hashes of every completely recorded boundary manifest."""
    return frozenset(projection.execution.boundary_manifests)


def file_state_path_manifest_hashes_view(projection: GraphProjection) -> frozenset[str]:
    """Return the hashes of every completely recorded file-state path inventory."""
    return frozenset(projection.execution.file_state_path_manifests)


MAX_EXHAUSTED_UNIT_FINDINGS = 5
MAX_EXHAUSTED_UNIT_FINDING_CHARS = 300


def _unit_findings(projection: GraphProjection, source_record_ids: tuple[str, ...]) -> list[str]:
    """Summarize the records that exhausted a unit, one short line each."""
    findings: list[str] = []
    for record_id in source_record_ids:
        record = projection.records.by_id.get(record_id)
        if isinstance(record, VerificationReportRecord):
            assessment = _revision_assessment(projection, record)
            findings.extend(
                f"{grade.requirement_id} {grade.grade}: {grade.reason or 'no reason given'}"
                for grade in assessment.report_only_failures
            )
            findings.extend(
                f"{item.source_field}[{item.index}] {grade.grade}: {grade.reason}"
                for item, grade in assessment.failed_grades
            )
            findings.extend(
                f"check {receipt.command_id} {receipt.status}: {receipt.record_id}"
                for receipt in assessment.failed_checks
                if receipt.record_id not in source_record_ids
            )
        elif isinstance(record, CheckResultRecord):
            tail = (record.value.stderr_tail or record.value.stdout_tail).strip()
            last_line = tail.splitlines()[-1] if tail else "no output"
            findings.append(f"check {record.value.command_id} {record.value.status}: {last_line}")
        elif isinstance(record, CandidateRecord) and record.value.status == "incomplete":
            findings.append(f"ended without submitting: {record.value.summary}")
        elif isinstance(record, RecoveryPlanRecord):
            findings.append(
                f"escalation planner: {record.value.reason or 'asked for an operator decision'}"
            )
    return [finding[:MAX_EXHAUSTED_UNIT_FINDING_CHARS] for finding in findings]


def exhausted_unit_summaries_view(projection: GraphProjection) -> list[dict[str, Any]]:
    """Summarize each task unit waiting for an operator after spending its revisions."""
    summaries: list[dict[str, Any]] = []
    for unit_id, task in sorted(projection.tasks.items()):
        unit = task.unit
        if unit is None or unit.status != "exhausted":
            continue
        worker = projection.nodes.get(unit.worker_node_id)
        payload: Mapping[str, Any] = (
            worker.spec.dispatch_payload if worker is not None else FrozenMap()
        )
        try:
            findings = _unit_findings(projection, unit.exhausted_source_record_ids)
        except RevisionEvidenceError as exc:
            # Projection readback and persistence must still explain the block.
            # Escalation and revision dispatch use the strict query directly.
            findings = [f"Review evidence unavailable: {exc}"[:MAX_EXHAUSTED_UNIT_FINDING_CHARS]]
        summaries.append(
            {
                "unit_id": unit_id,
                "worker_node_id": unit.worker_node_id,
                "step_id": payload.get("step_id"),
                "task_id": payload.get("task_id"),
                "title": payload.get("title"),
                "revision": unit.revision,
                "revision_budget": unit.revision_budget,
                "current_candidate_id": unit.current_candidate_id,
                "findings": findings[:MAX_EXHAUSTED_UNIT_FINDINGS],
            }
        )
    return summaries


# How a past revision ended, by the reason the next one opened.
_REVISION_OUTCOMES = {"incomplete_submission": "incomplete"}


def task_unit_progress_view(projection: GraphProjection) -> list[dict[str, Any]]:
    """Summarize each task unit for run summaries: its phase and attempt N of M.

    A unit's region task state cannot say this. It reads `needs_revision`
    while a later revision is building, and `pending` while the evaluators
    judge a submitted candidate.
    """
    summaries: list[dict[str, Any]] = []
    for unit_id, task in sorted(projection.tasks.items()):
        unit = task.unit
        if unit is None:
            continue
        worker = projection.nodes.get(unit.worker_node_id)
        worker_state = worker.runtime.state if worker is not None else None
        if unit.status == "closed":
            phase = "completed"
        elif unit.status == "exhausted":
            phase = "pending_user_action"
        elif unit.status == "escalating":
            phase = "recovering"
        elif worker_state == "suspended" and task_builder_checkpoint_view(
            projection, unit.worker_node_id
        ):
            phase = "pending_user_action"
        elif worker_state == "submitted":
            phase = "verifying"
        elif worker_state == "failed":
            phase = "failed"
        elif (
            worker_state in {"leased", "running", "suspended"}
            or unit.revision > 1
            or unit.builder_checkpoints
        ):
            phase = "building"
        else:
            phase = "pending"
        attempts = [
            {
                "attempt_num": opened.revision - 1,
                "outcome": _REVISION_OUTCOMES.get(opened.reason, "revision_needed"),
            }
            for opened in unit.revisions
        ]
        if unit.status == "closed":
            attempts.append({"attempt_num": unit.revision, "outcome": "passed"})
        elif unit.status in {"exhausted", "escalating"}:
            attempts.append({"attempt_num": unit.revision, "outcome": "failed"})
        summaries.append(
            {
                "unit_id": unit_id,
                "status": unit.status,
                "phase": phase,
                "revision": unit.revision,
                "revision_budget": unit.revision_budget,
                "attempts": attempts,
            }
        )
    return summaries


def task_unit_escalation_brief_view(
    projection: GraphProjection, escalation_node_id: str
) -> dict[str, Any] | None:
    """The facts an escalation planner judges: the task, its attempts and findings."""
    for unit_id, task in sorted(projection.tasks.items()):
        unit = task.unit
        if unit is None or unit.escalation_node_id != escalation_node_id:
            continue
        worker = projection.nodes.get(unit.worker_node_id)
        payload: Mapping[str, Any] = (
            worker.spec.dispatch_payload if worker is not None else FrozenMap()
        )
        brief: dict[str, Any] = {
            "unit_id": unit_id,
            "step_id": payload.get("step_id"),
            "task_id": payload.get("task_id"),
            "title": payload.get("title"),
            "task_context": payload.get("task_context"),
            "attempts_used": unit.revision,
            "attempt_budget": unit.revision_budget,
            "revisions": [
                {
                    "revision": revision.revision,
                    "reason": revision.reason,
                    "previous_candidate_id": revision.base_candidate_id,
                    "findings": _unit_findings(projection, revision.source_record_ids),
                }
                for revision in unit.revisions
            ],
            "latest_findings": _unit_findings(projection, unit.exhausted_source_record_ids),
            "builder_checkpoints": [
                item.model_dump(mode="json", exclude={"execution_id", "snapshot_id"})
                for item in unit.builder_checkpoints[-6:]
            ],
            "builder_checkpoint_count": len(unit.builder_checkpoints),
        }
        snapshot = output_record_payload_view(projection, "routine-snapshot-record")
        if (
            isinstance(snapshot, RoutineSnapshotRecord)
            and snapshot.value.program
            and snapshot.value.program.get("definition", {}).get("escalation_history") is True
        ):
            # Only the reports cited when this unit reopened are historical
            # inputs. The current failure remains separate in latest_findings.
            reviews: list[dict[str, Any]] = []
            for opened in unit.revisions:
                # Replaying after an extension must not grant the original
                # planner access to the retry it authorized or later reviews.
                if unit.directives and opened.position > unit.directives[0].position:
                    break
                feedback = task_revision_feedback_view(
                    projection, unit.worker_node_id, revision=opened.revision
                )
                if feedback is None:
                    raise RevisionEvidenceError(f"missing revision {opened.revision} for {unit_id}")
                for report in feedback.verification_reports:
                    reviews.append(
                        {
                            "revision": opened.revision - 1,
                            "record_id": report.record_id,
                            "candidate_id": opened.base_candidate_id,
                            "producer_node_id": report.producer_node_id,
                            "grades": [
                                grade.model_dump(mode="json") for grade in report.value.grades
                            ],
                        }
                    )
            brief["prior_reviews"] = reviews
        return brief
    return None
