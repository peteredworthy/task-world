"""Callback acknowledgement, submission, appeal, decision, and support command handlers."""

from collections.abc import Callable
import posixpath
from typing import Any, cast
from orchestrator.graph.callbacks import (
    CallbackOutcome,
    CallbackRequest,
    validate_callback,
    callback_payload_identity,
)
from orchestrator.graph.command_types import IdGenerator
from orchestrator.graph.compiler import expand_proposal
from orchestrator.graph.commands.lifecycle import DEFAULT_OVERSIGHT_MAX_ATTEMPTS
from orchestrator.graph.command_models import (
    DECISION_NODE_KINDS,
    AcknowledgeStartCommand,
    CommandInvocation,
    GatekeeperCostCommandRow,
    RaiseAppealCommand,
    RecordCleanupAppliedCommand,
    RecordDecisionCommand,
    RecordGatekeeperVerdictsCommand,
    RecordNodeUsageCommand,
    RecordRequirementRevisionCommand,
    RecordSupportEvidenceCommand,
    SubmitCallbackCommand,
)
from orchestrator.graph._error_rendering import safe_exception_reason
from orchestrator.graph.contracts import (
    DEFAULT_NODE_CONTRACTS,
    PortContract,
    binding_policy,
    input_port_contract,
    merge_bound_record_ids,
    output_port_contract,
    validate_output_record,
)
from orchestrator.graph.models import (
    Actor,
    ActorKind,
    AnalysisSummaryRecord,
    AppealOpenedPayload,
    ApprovalDecisionRecordedPayload,
    ArtifactReferenceRecord,
    AuthorityDecisionRecordedPayload,
    AuthorityDecisionRecord,
    CandidateRecord,
    CheckResultRecord,
    CleanupAppliedPayload,
    CleanupRequestedPayload,
    CleanupRequestedProjection,
    DecisionAnswerRecord,
    DecisionRecord,
    EdgeProjection,
    EventEnvelope,
    FileStateRecord,
    GatekeeperCostRecordedPayload,
    GatekeeperVerdictRow,
    GapClassificationRecord,
    GraphPatchProposalRecord,
    NodeUsageRecordedPayload,
    OutputRecord,
    OversightDecisionRecordedPayload,
    PlannerSessionStateChangedPayload,
    RecoveryPlanRecord,
    RequirementRecord,
    RequirementRevisionPayload,
    SemanticArtifactRecord,
    SemanticSchemaDeclarationRecord,
    SupportEvidencePayload,
    VerificationReportRecord,
    record_selector_matches,
)
from orchestrator.graph.semantic_artifacts import (
    semantic_declaration_conflict,
    validate_semantic_artifact_content,
)
from orchestrator.graph.semantic_applicability import correction_superseded_task_region_id
from orchestrator.graph.scheduler import ResourceClaim, claims_conflict
from orchestrator.graph.decisions import (
    VERIFICATION_JUDGMENT_SCHEMA_ID,
    VERIFICATION_JUDGMENT_SCHEMA_VERSION,
    resolve_decision_applicability,
    resolve_verification_decision_context,
)
from orchestrator.graph.verification_decision import verification_decision_citations
from orchestrator.graph.projection_queries import (
    EvidenceClosureError,
    active_requirement_versions_view,
    cleanup_applied_ids_view,
    cleanup_requested_events_view,
    edges_view,
    evidence_closure_for_node,
    execution_attempts_view,
    file_state_records_view,
    input_bindings_for_node_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    node_states_view,
    node_task_regions_view,
    output_record_payload_view,
    output_record_payloads_view,
    semantic_schema_declarations_view,
    planner_sessions_view,
    recorded_node_usage_keys_view,
    run_state as query_run_state,
)
from orchestrator.graph.commands.patches import node_created_event
from orchestrator.graph.event_emission import command_rejected, typed_lease_event_payload
from orchestrator.graph.patch_task_units import (
    suppress_unit_failure_binding,
    suppress_unaccepted_unit_binding,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.program import program_submission_error
from orchestrator.graph.verification_assessment import declared_grade_failures

GAP_CLASSIFICATION_PORTS = frozenset({"gap_plan", "gap_classification", "classified_gap"})
ANALYSIS_SUMMARY_PORTS = frozenset({"analysis_summary", "planning_summary", "region_summary"})
GRAPH_PATCH_PROPOSAL_PORTS = frozenset({"graph_patch_proposal", "graph_patch"})


def _apply_record_node_usage(
    projection: GraphProjection,
    payload: RecordNodeUsageCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    usage_count = len(payload.usage)
    events: list[EventEnvelope] = []
    for usage_index, usage in enumerate(payload.usage):
        usage_key = f"{payload.execution_id}:{usage_index}"
        if usage_key in recorded_node_usage_keys_view(projection):
            continue
        event_payload = NodeUsageRecordedPayload(
            node_id=payload.node_id,
            node_kind=payload.node_kind,
            node_role=payload.node_role,
            profile=payload.profile,
            execution_id=payload.execution_id,
            usage_index=usage_index,
            usage_count=usage_count,
            usage_key=usage_key,
            num_actions=payload.num_actions if usage_index == 0 else 0,
            **usage.model_dump(mode="json"),
        )
        events.append(make_event("node_usage_recorded", event_payload.model_dump(mode="json")))
    return events


def _release_active_node_leases(
    projection: GraphProjection,
    node_id: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    output: list[EventEnvelope] = []
    for lease_id, lease in sorted(leases_view(projection).items()):
        if lease.node_id != node_id or lease.state not in {"active", "suspended"}:
            continue
        payload: dict[str, Any] = {
            "node_id": node_id,
            "lease_id": lease_id,
        }
        generation = lease.generation
        if isinstance(generation, int) and not isinstance(generation, bool):
            payload["generation"] = generation
        output.append(
            make_event("lease_released", typed_lease_event_payload("lease_released", payload))
        )
    return output


def apply_callback_command(
    projection: GraphProjection,
    events: list[EventEnvelope],
    payload: SubmitCallbackCommand,
    run_id: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    *,
    allow_recorded_runner_execution: bool = False,
) -> list[EventEnvelope]:
    callback_payload = _canonical_external_callback_payload(
        _callback_payload(payload),
        payload.node_id,
    )
    # Mutating-ness is derived from the callback's actual effects, never trusted
    # from the caller's flag: completing the node or carrying output records IS
    # a mutation, so a callback claiming is_mutating=False cannot bypass the
    # running-state and suspended-lease guards.
    has_effects = payload.complete_node or bool((callback_payload or {}).get("output_records"))
    request = CallbackRequest(
        run_id=run_id,
        node_id=payload.node_id,
        execution_id=payload.execution_id,
        lease_id=payload.lease_id,
        lease_generation=payload.lease_generation,
        base_snapshot_id=payload.base_snapshot_id,
        observed_graph_position=payload.observed_graph_position,
        idempotency_key=payload.idempotency_key,
        payload=callback_payload,
        is_mutating=payload.is_mutating or has_effects,
    )
    result = validate_callback(request, projection, events)

    payload_hash, payload_size_bytes = callback_payload_identity(request.payload)
    record_ids = _callback_record_ids(request.payload)

    event_payload = {
        "node_id": request.node_id,
        "lease_id": request.lease_id,
        "lease_generation": request.lease_generation,
        "execution_id": request.execution_id,
        "idempotency_key": request.idempotency_key,
        "payload_hash": payload_hash,
        "payload_size_bytes": payload_size_bytes,
        "record_ids": record_ids,
        "reason": result.reason,
    }
    if result.outcome == CallbackOutcome.REJECTED_STALE:
        return [make_event("callback_rejected_stale", event_payload)]
    if (
        payload.execution_id in execution_attempts_view(projection)
        and not allow_recorded_runner_execution
    ):
        return [
            command_rejected(
                make_event,
                "submit_callback",
                "managed runner execution with baseline requires boundary finalization",
            )
        ]
    if result.outcome in {
        CallbackOutcome.REJECTED_CONFLICT,
        CallbackOutcome.REJECTED_IDEMPOTENCY_CONFLICT,
    }:
        return [make_event("callback_rejected_conflict", event_payload)]
    if result.outcome == CallbackOutcome.DUPLICATE_IDEMPOTENT:
        return [
            make_event(
                "callback_duplicate_returned",
                {**event_payload, "prior_result": result.prior_result},
            )
        ]

    lease_node_id = _lease_node_id(projection, request.lease_id)
    expected_producer_node_id = lease_node_id or request.node_id
    if lease_node_id is not None and request.node_id != lease_node_id:
        return [
            make_event(
                "callback_rejected_conflict",
                {
                    **event_payload,
                    "reason": (
                        "callback node_id does not match lease node: "
                        f"{request.node_id} != {lease_node_id}"
                    ),
                },
            )
        ]
    provenance_conflict = _output_record_provenance_conflict(request, expected_producer_node_id)
    if provenance_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": provenance_conflict},
            )
        ]
    file_state_rejection_conflict = _file_state_rejected_conflict(
        request,
        expected_producer_node_id,
    )
    if file_state_rejection_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": file_state_rejection_conflict},
            )
        ]
    file_state_authority_conflict = _file_state_authority_conflict(
        projection,
        request,
    )
    if file_state_authority_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": file_state_authority_conflict},
            )
        ]
    verification_conflict = _verification_record_conflict(
        projection,
        request,
        expected_producer_node_id,
    )
    if verification_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": verification_conflict},
            )
        ]
    output_contract_conflict = _output_record_contract_conflict(
        projection,
        request,
        expected_producer_node_id,
    )
    if output_contract_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": output_contract_conflict},
            )
        ]
    missing_output_conflict = _required_output_record_conflict(
        projection,
        request,
        expected_producer_node_id,
        successful_completion=(payload.complete_node and payload.new_state == "completed"),
    )
    if missing_output_conflict is not None:
        return [
            make_event(
                "callback_rejected_conflict",
                {**event_payload, "reason": missing_output_conflict},
            )
        ]

    accepted = make_event("callback_accepted", event_payload)
    output: list[EventEnvelope] = [accepted]
    output.extend(_file_state_rejected_events(request, make_event))
    output.extend(
        _accepted_output_record_events(
            projection,
            request,
            expected_producer_node_id,
            make_event,
        )
    )
    if payload.complete_node:
        output.append(
            make_event(
                "node_state_changed",
                {
                    "node_id": request.node_id,
                    "new_state": payload.new_state,
                    "trigger": "callback_accepted",
                },
            )
        )
        output.append(
            make_event(
                "lease_released",
                typed_lease_event_payload(
                    "lease_released",
                    {
                        "node_id": request.node_id,
                        "lease_id": request.lease_id,
                        "generation": request.lease_generation,
                    },
                ),
            )
        )
        session_event = _planner_session_state_event(
            projection,
            request.node_id,
            "suspended",
            request.lease_generation,
            make_event,
        )
        if session_event is not None:
            output.append(session_event)
    from orchestrator.graph.commands.schedule import source_repair_events

    output.extend(source_repair_events(projection, events, output, make_event))
    return output


def _lease_node_id(projection: GraphProjection, lease_id: str) -> str | None:
    lease = leases_view(projection).get(lease_id)
    if lease is None:
        return None
    node_id = lease.node_id
    return node_id if isinstance(node_id, str) else None


def _callback_record_ids(payload: dict[str, Any] | None) -> list[str]:
    if payload is None:
        return []
    output = payload.get("output_records")
    if not isinstance(output, list):
        return []
    record_ids: list[str] = []
    for raw_item in cast(list[Any], output):
        if not isinstance(raw_item, dict):
            continue
        record_id = cast(dict[str, Any], raw_item).get("record_id")
        if isinstance(record_id, str):
            record_ids.append(record_id)
    return record_ids


def _output_record_provenance_conflict(
    request: CallbackRequest,
    expected_producer_node_id: str,
) -> str | None:
    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        return None

    for index, raw_record in enumerate(cast(list[Any], raw_records)):
        if not isinstance(raw_record, dict):
            continue
        record_payload = cast(dict[str, Any], raw_record)
        producer_node_id = record_payload.get("producer_node_id", expected_producer_node_id)
        if producer_node_id != expected_producer_node_id:
            return (
                "output record producer_node_id does not match lease node "
                f"at index {index}: {producer_node_id} != {expected_producer_node_id}"
            )
        if record_payload.get("record_kind") == "file_state":
            node_id = record_payload.get("node_id", expected_producer_node_id)
            if node_id != expected_producer_node_id:
                return (
                    "file_state record node_id does not match lease node "
                    f"at index {index}: {node_id} != {expected_producer_node_id}"
                )
    return None


def _file_state_rejected_conflict(
    request: CallbackRequest,
    expected_producer_node_id: str,
) -> str | None:
    rejection = request.payload.get("file_state_rejected") if request.payload is not None else None
    if not isinstance(rejection, dict):
        return None
    rejection_payload = cast(dict[str, Any], rejection)
    node_id = rejection_payload.get("node_id", expected_producer_node_id)
    if node_id != expected_producer_node_id:
        return (
            "file_state_rejected node_id does not match lease node: "
            f"{node_id} != {expected_producer_node_id}"
        )
    producer_node_id = rejection_payload.get("producer_node_id", expected_producer_node_id)
    if producer_node_id != expected_producer_node_id:
        return (
            "file_state_rejected producer_node_id does not match lease node: "
            f"{producer_node_id} != {expected_producer_node_id}"
        )
    return None


def _file_state_authority_conflict(
    projection: GraphProjection,
    request: CallbackRequest,
) -> str | None:
    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        return None
    lease = leases_view(projection).get(request.lease_id)
    if lease is None:
        return None
    node_id = _lease_node_id(projection, request.lease_id) or request.node_id
    if node_kinds_view(projection).get(node_id) != "worker":
        return None
    raw_claims = lease.resource_claims
    write_claims: list[ResourceClaim] = []
    for raw_claim in raw_claims:
        write_claims.append(claim_from_dict(raw_claim))
    for index, raw_record in enumerate(cast(list[Any], raw_records)):
        if not isinstance(raw_record, dict):
            continue
        record_payload = cast(dict[str, Any], raw_record)
        if record_payload.get("record_kind") != "file_state":
            continue
        changed_paths = _file_state_changed_paths(record_payload)
        unauthorized = [
            path for path in changed_paths if not _repo_write_claim_covers_path(write_claims, path)
        ]
        if unauthorized:
            return (
                f"file_state path outside lease write authority at index {index}: {unauthorized[0]}"
            )
    return None


def _file_state_changed_paths(record_payload: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for field in (
        "paths",
        "tracked",
        "untracked",
        "ignored",
        "external",
        "classifications",
        "residue",
        "rejected_paths",
    ):
        raw_entries = record_payload.get(field)
        if not isinstance(raw_entries, list):
            continue
        for raw_entry in cast(list[Any], raw_entries):
            if not isinstance(raw_entry, dict):
                continue
            entry = cast(dict[str, Any], raw_entry)
            if entry.get("classification") == "tool_cache":
                continue
            path = entry.get("path")
            if isinstance(path, str) and path not in paths:
                paths.append(path)
    return paths


def _repo_write_claim_covers_path(write_claims: list[ResourceClaim], path: str) -> bool:
    if not _file_state_path_is_repo_relative(path):
        return False
    requested = ResourceClaim(mode="read", scope="repo", paths=[path])
    return any(
        _claim_is_repo_write(claim) and claims_conflict(requested, claim) for claim in write_claims
    )


def _claim_is_repo_write(claim: ResourceClaim) -> bool:
    return claim.mode == "write" and claim.scope == "repo" and _claim_paths_are_repo_relative(claim)


def _claim_paths_are_repo_relative(claim: ResourceClaim) -> bool:
    return all(_file_state_path_is_repo_relative(path) for path in claim.paths)


def _file_state_path_is_repo_relative(path: str) -> bool:
    if path == "":
        return False
    if path.startswith("/"):
        return False
    normalized = posixpath.normpath(path)
    return normalized != ".." and not normalized.startswith("../")


def _file_state_rejected_events(
    request: CallbackRequest,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    rejection = request.payload.get("file_state_rejected") if request.payload is not None else None
    if not isinstance(rejection, dict):
        return []
    payload = dict(cast(dict[str, Any], rejection))
    payload.setdefault("record_id", f"file-state-rejected-{request.node_id}-{request.execution_id}")
    payload["record_kind"] = "file_state"
    payload["record_type"] = "file_state"
    payload.setdefault("producer_node_id", request.node_id)
    payload["port"] = "file_state"
    payload["schema"] = "FileStateRecord"
    payload.setdefault("base_snapshot_id", request.base_snapshot_id)
    payload.setdefault("paths", [])
    for key in ("node_id", "execution_id", "lease_id", "lease_generation"):
        payload.pop(key, None)
    return [make_event("file_state_rejected", payload)]


def _output_record_contract_conflict(
    projection: GraphProjection,
    request: CallbackRequest,
    expected_producer_node_id: str,
) -> str | None:
    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        return None

    typed_raw_records = cast(list[Any], raw_records)
    file_state_records = _same_callback_file_state_records(
        typed_raw_records,
        expected_producer_node_id,
    )
    node_kind = node_kinds_view(projection).get(expected_producer_node_id)
    if not isinstance(node_kind, str):
        return f"output records produced by unknown node: {expected_producer_node_id}"
    node_role = node_roles_view(projection).get(expected_producer_node_id)
    typed_role = node_role if isinstance(node_role, str) else None
    node_payload = node_payload_view(projection, expected_producer_node_id) or {}
    typed_declared_outputs = _typed_declared_outputs(node_payload.get("outputs"))
    if node_payload.get("program_operation"):
        kinds = [
            cast(dict[str, Any], record).get("record_type")
            for record in typed_raw_records
            if isinstance(record, dict)
        ]
        if kinds.count("semantic_artifact") != 1 or (
            len(kinds) != 1
            and not (typed_role == "data_agent" and len(kinds) == 2 and "file_state" in kinds)
        ):
            return "program producers must submit exactly one semantic artifact"
    for index, raw_record in enumerate(typed_raw_records):
        if not isinstance(raw_record, dict):
            return f"malformed output record at index {index}"
        record_payload = dict(cast(dict[str, Any], raw_record))
        if record_payload.get("record_kind") == "file_state":
            record_payload.setdefault("port", "file_state")
            record_payload.setdefault("record_type", "file_state")
        if record_payload.get("record_kind") == "verification":
            record_payload.setdefault("port", "verification_report")
        record_run_id = record_payload.get("run_id")
        if record_run_id is not None and record_run_id != request.run_id:
            return f"output record at index {index} run_id does not match callback run: {record_run_id}"
        if _is_candidate_record_payload(record_payload):
            record_payload = _candidate_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            supersession_conflict = _candidate_supersession_conflict(
                projection,
                node_payload,
                record_payload,
                index,
            )
            if supersession_conflict is not None:
                return supersession_conflict
            expected_file_state_ids = _file_state_record_ids_for_candidate(
                record_payload,
                file_state_records,
            )
            citation_conflict = _candidate_file_state_citation_conflict(
                record_payload,
                expected_file_state_ids,
                index,
            )
            if citation_conflict is not None:
                return citation_conflict
        if is_check_result_record_payload(record_payload):
            record_payload = _check_result_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            citation_conflict = _evaluated_record_citation_conflict(
                projection,
                expected_producer_node_id,
                record_payload,
                index,
            )
            if citation_conflict is not None:
                return citation_conflict
        error = validate_output_record(
            node_kind=node_kind,
            node_role=typed_role,
            record_payload=record_payload,
            index=index,
            declared_outputs=typed_declared_outputs,
        )
        if error is not None:
            return error
        if _is_candidate_record_payload(record_payload):
            try:
                CandidateRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_candidate_record",
                    message=f"candidate record at index {index} is invalid",
                )
        if is_check_result_record_payload(record_payload):
            try:
                check_result = CheckResultRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_check_result_record",
                    message=f"check_result record at index {index} is invalid",
                )
            status = check_result.value.status
            classification = check_result.value.classification
            if (
                (status == "passed" and classification != "passed")
                or (status == "timeout" and classification != "timeout")
                or (status == "failed" and classification in {"passed", "timeout"})
            ):
                return (
                    f"check_result record at index {index} has inconsistent "
                    f"status {status!r} and classification {classification!r}"
                )
        if is_verification_report_record_payload(record_payload):
            citation_conflict = _evaluated_record_citation_conflict(
                projection,
                expected_producer_node_id,
                record_payload,
                index,
            )
            if citation_conflict is not None:
                return citation_conflict
            try:
                _parse_verification_report_record(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_verification_record",
                    message=f"verification record at index {index} is invalid",
                )
        if _is_gap_classification_record_payload(record_payload):
            record_payload = _gap_classification_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                GapClassificationRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_gap_classification_record",
                    message=f"gap classification record at index {index} is invalid",
                )
        if _is_analysis_summary_record_payload(record_payload):
            record_payload = _analysis_summary_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                AnalysisSummaryRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_analysis_summary_record",
                    message=f"analysis_summary record at index {index} is invalid",
                )
        if _is_graph_patch_proposal_record_payload(record_payload):
            record_payload = _graph_patch_proposal_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                GraphPatchProposalRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_graph_patch_proposal_record",
                    message=f"graph_patch_proposal record at index {index} is invalid",
                )
        if _is_artifact_reference_record_payload(record_payload):
            record_payload = _artifact_reference_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                ArtifactReferenceRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_artifact_reference_record",
                    message=f"artifact_reference record at index {index} is invalid",
                )
        if _is_semantic_schema_declaration_payload(record_payload):
            try:
                declaration = SemanticSchemaDeclarationRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_semantic_schema_declaration",
                    message=f"semantic schema declaration at index {index} is invalid",
                )
            authority_error = _semantic_declaration_authority_error(
                declaration, node_kind, typed_role
            )
            if authority_error is not None:
                return authority_error
            conflict = semantic_declaration_conflict(
                declaration,
                semantic_schema_declarations_view(projection),
            )
            if conflict is not None:
                return conflict
        if _is_semantic_artifact_payload(record_payload):
            try:
                artifact = SemanticArtifactRecord.model_validate(record_payload)
            except ValueError as exc:
                return safe_exception_reason(
                    exc,
                    code="invalid_semantic_artifact",
                    message=f"semantic artifact at index {index} is invalid",
                )
            authority_error = _semantic_artifact_authority_error(
                artifact,
                node_kind,
                typed_role,
                projection,
            )
            if authority_error is not None:
                return authority_error
            if node_payload.get("program_operation"):
                error = program_submission_error(
                    projection,
                    request.node_id,
                    request.execution_id,
                    request.base_snapshot_id,
                    artifact,
                )
                if error is not None:
                    return error
            content_error = validate_semantic_artifact_content(
                artifact,
                semantic_schema_declarations_view(projection),
            )
            if content_error is not None:
                return content_error
    return None


def _accepted_output_record_events(
    projection: GraphProjection,
    request: CallbackRequest,
    expected_producer_node_id: str,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        return []

    typed_raw_records = cast(list[Any], raw_records)
    file_state_records = _same_callback_file_state_records(
        typed_raw_records,
        expected_producer_node_id,
    )
    # File-state records are prerequisites for candidate/output records that
    # cite them.  Publish those accepted records first only when this callback
    # actually creates such a relationship; preserve ordinary callback order.
    cites_same_callback_file_state = any(
        isinstance(raw_record, dict)
        and _is_candidate_record_payload(cast(dict[str, Any], raw_record))
        and bool(
            _file_state_record_ids_for_candidate(
                cast(dict[str, Any], raw_record), file_state_records
            )
        )
        for raw_record in typed_raw_records
    )
    if cites_same_callback_file_state:
        ordered_raw_records: list[Any] = [
            *[
                raw_record
                for raw_record in typed_raw_records
                if isinstance(raw_record, dict)
                and cast(dict[str, Any], raw_record).get("record_kind") == "file_state"
            ],
            *[
                raw_record
                for raw_record in typed_raw_records
                if not (
                    isinstance(raw_record, dict)
                    and cast(dict[str, Any], raw_record).get("record_kind") == "file_state"
                )
            ],
        ]
    else:
        ordered_raw_records = typed_raw_records
    output: list[EventEnvelope] = []
    for raw_record in ordered_raw_records:
        if not isinstance(raw_record, dict):
            continue
        record_payload = dict(cast(dict[str, Any], raw_record))
        record_payload.setdefault("producer_node_id", expected_producer_node_id)
        if record_payload.get("record_kind") == "file_state":
            record_payload.setdefault("port", "file_state")
            record_payload.setdefault("record_type", "file_state")
        if is_verification_report_record_payload(record_payload):
            output.extend(
                _accepted_verification_record_events(
                    projection,
                    request,
                    expected_producer_node_id,
                    record_payload,
                    make_event,
                )
            )
            continue
        if record_payload.get("record_kind") == "file_state":
            output.extend(
                _accepted_file_state_record_events(
                    projection,
                    expected_producer_node_id,
                    record_payload,
                    make_event,
                )
            )
            continue
        if is_check_result_record_payload(record_payload):
            _add_evaluated_record_citations(record_payload, projection, expected_producer_node_id)
            record_payload = _check_result_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                record = CheckResultRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_candidate_record_payload(record_payload):
            _add_candidate_file_state_citations(
                record_payload,
                _file_state_record_ids_for_candidate(record_payload, file_state_records),
            )
            record_payload = _candidate_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            superseded_region_id = correction_superseded_task_region_id(
                projection,
                node_payload_view(projection, expected_producer_node_id) or {},
            )
            record_payload.pop("supersedes_task_region_id", None)
            record_payload.pop("supersedes_task_region_ids", None)
            if superseded_region_id is not None:
                record_payload["supersedes_task_region_id"] = superseded_region_id
            try:
                record = CandidateRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            payload["provenance"] = {
                **(record.provenance or {}),
                "producer_lease_id": request.lease_id,
                "producer_execution_id": request.execution_id,
                "producer_lease_generation": request.lease_generation,
            }
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_gap_classification_record_payload(record_payload):
            record_payload = _gap_classification_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                record = GapClassificationRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_analysis_summary_record_payload(record_payload):
            record_payload = _analysis_summary_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                record = AnalysisSummaryRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if record_payload.get("record_type") == "recovery_plan":
            try:
                record = RecoveryPlanRecord.model_validate(record_payload)
            except ValueError:
                # Contract validation already rejected malformed callback
                # records. Keep this defensive parse aligned with the other
                # typed acceptance branches.
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_graph_patch_proposal_record_payload(record_payload):
            record_payload = _graph_patch_proposal_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                record = GraphPatchProposalRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_artifact_reference_record_payload(record_payload):
            record_payload = _artifact_reference_record_payload_for_validation(
                record_payload,
                expected_producer_node_id,
            )
            try:
                record = ArtifactReferenceRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_semantic_schema_declaration_payload(record_payload):
            try:
                record = SemanticSchemaDeclarationRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if _is_semantic_artifact_payload(record_payload):
            try:
                record = SemanticArtifactRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json")
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                make_event(kind, op)
                for kind, op in expand_proposal(projection, request.run_id, record)
            )
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        if record_payload.get("record_type") == "decision_answer":
            try:
                record = DecisionAnswerRecord.model_validate(record_payload)
            except ValueError:
                continue
            payload = record.model_dump(mode="json", by_alias=True)
            output.append(make_event("output_record_accepted", payload))
            output.extend(
                _input_bound_events_for_record(
                    projection,
                    record.producer_node_id,
                    record.port,
                    record.record_id,
                    payload,
                    make_event,
                )
            )
            continue
        try:
            record = OutputRecord.model_validate(record_payload)
        except ValueError:
            continue
        payload = record.model_dump(mode="json")
        payload["provenance"] = {
            **(record.provenance or {}),
            "producer_lease_id": request.lease_id,
            "producer_execution_id": request.execution_id,
            "producer_lease_generation": request.lease_generation,
        }
        output.append(make_event("output_record_accepted", payload))
        output.extend(
            _input_bound_events_for_record(
                projection,
                record.producer_node_id,
                record.port,
                record.record_id,
                record.model_dump(mode="json"),
                make_event,
            )
        )
    return output


def _accepted_file_state_record_events(
    projection: GraphProjection,
    expected_producer_node_id: str,
    record_payload: dict[str, Any],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    record_payload.setdefault("producer_node_id", expected_producer_node_id)
    record_payload.setdefault("paths", [])
    try:
        record = FileStateRecord.model_validate(record_payload)
    except ValueError:
        return []
    payload = record.model_dump(mode="json")
    # ``file_state_accepted`` is the sole durable owner. Historical streams
    # containing the old full/full pair remain replayable and deduplicate by
    # record identity in the projection.
    output = [make_event("file_state_accepted", payload)]
    output.extend(
        _input_bound_events_for_record(
            projection,
            record.producer_node_id or expected_producer_node_id,
            record.port,
            record.record_id,
            payload,
            make_event,
        )
    )
    return output


def _verification_record_conflict(
    projection: GraphProjection,
    request: CallbackRequest,
    expected_producer_node_id: str,
) -> str | None:
    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        return None

    for index, raw_record in enumerate(cast(list[Any], raw_records)):
        if not isinstance(raw_record, dict):
            continue
        record_payload = cast(dict[str, Any], raw_record)
        if not is_verification_report_record_payload(record_payload):
            continue
        try:
            record = _parse_verification_report_record(record_payload)
        except ValueError as exc:
            return safe_exception_reason(
                exc,
                code="invalid_verification_record",
                message=f"verification record at index {index} is invalid",
            )
        if node_kinds_view(projection).get(expected_producer_node_id) != "verifier":
            return f"verification record at index {index} was not produced by a verifier"
        candidate_id = record.candidate_id
        if not _candidate_is_bound_to_verifier(projection, expected_producer_node_id, candidate_id):
            return (
                f"verification record candidate_id at index {index} is not bound "
                f"to verifier input: {candidate_id}"
            )
        applicability = resolve_decision_applicability(projection, expected_producer_node_id)
        typed_verification = applicability is not None and applicability.family == (
            "verification_decision"
        )
        if typed_verification:
            resolved = resolve_verification_decision_context(projection, expected_producer_node_id)
            records = output_record_payloads_view(projection)
            represented_requirement_ids = {
                requirement.value.id
                for obligation in resolved.obligation_table
                if obligation.source_field == "value.text"
                and isinstance(
                    requirement := records.get(obligation.source_record_or_node_identity),
                    RequirementRecord,
                )
            }
            grade_ids = [grade.requirement_id for grade in record.value.grades]
            if grade_ids != [
                requirement.value.id
                for obligation in resolved.obligation_table
                if obligation.source_field == "value.text"
                and isinstance(
                    requirement := records.get(obligation.source_record_or_node_identity),
                    RequirementRecord,
                )
            ]:
                return (
                    f"verification record at index {index} grades do not match exact "
                    "bound requirement obligations"
                )
            judgment_id = record.value.judgment_artifact_record_id
            judgment_payload: dict[str, Any] | None = None
            for item in cast(list[Any], raw_records):
                if not isinstance(item, dict):
                    continue
                candidate_payload = cast(dict[str, Any], item)
                if (
                    candidate_payload.get("record_id") == judgment_id
                    and candidate_payload.get("record_type") == "semantic_artifact"
                ):
                    judgment_payload = candidate_payload
                    break
            judgment_value = (
                cast(dict[str, Any], judgment_payload.get("value"))
                if judgment_payload is not None and isinstance(judgment_payload.get("value"), dict)
                else None
            )
            if (
                not isinstance(judgment_id, str)
                or judgment_value is None
                or judgment_value.get("schema_id") != VERIFICATION_JUDGMENT_SCHEMA_ID
                or judgment_value.get("schema_version") != VERIFICATION_JUDGMENT_SCHEMA_VERSION
                or record.evidence != {"judgment_artifact_record_id": judgment_id}
            ):
                return (
                    f"verification record at index {index} is missing its exact "
                    "versioned judgment artifact"
                )
        else:
            verifier = node_payload_view(projection, expected_producer_node_id) or {}
            try:
                failures = declared_grade_failures(
                    verifier, ((g.requirement_id, g.grade) for g in record.value.grades)
                )
            except ValueError as error:
                return str(error)
            if failures is not None and bool(failures) != (record.outcome == "failed"):
                return "verification outcome conflicts with declared thresholds"
            represented_requirement_ids = set(active_requirement_versions_view(projection))
            represented_requirement_ids.update(
                item.value.id
                for item in output_record_payloads_view(projection).values()
                if isinstance(item, RequirementRecord) and item.value.source == "routine"
            )
        # An empty rubric has no grades to report. Treat an empty list as the
        # complete evaluation of that rubric; once requirements exist, a
        # verifier must still provide grades and the coverage checks below
        # remain authoritative.
        if not typed_verification and not record.value.grades and represented_requirement_ids:
            return f"verification record at index {index} missing grades"
        for grade in record.value.grades:
            if grade.requirement_id not in represented_requirement_ids:
                return (
                    f"verification record at index {index} grades unrepresented requirement: "
                    f"{grade.requirement_id}"
                )
        record_payload = record.model_dump(mode="json")
        citation_conflict = _evaluated_record_citation_conflict(
            projection,
            expected_producer_node_id,
            record_payload,
            index,
        )
        if citation_conflict is not None:
            return citation_conflict
    return None


def _required_output_record_conflict(
    projection: GraphProjection,
    request: CallbackRequest,
    expected_producer_node_id: str,
    *,
    successful_completion: bool,
) -> str | None:
    if not successful_completion:
        return None

    node_kind = node_kinds_view(projection).get(expected_producer_node_id)
    if not isinstance(node_kind, str):
        return f"output records produced by unknown node: {expected_producer_node_id}"
    node_role = node_roles_view(projection).get(expected_producer_node_id)
    typed_role = node_role if isinstance(node_role, str) else None
    contract = DEFAULT_NODE_CONTRACTS.contract_for(node_kind, typed_role)
    if contract is None:
        return f"output records produced by unknown node type: {node_kind}"

    payload = node_payload_view(projection, expected_producer_node_id) or {}
    declared_outputs = _typed_declared_outputs(payload.get("outputs"))
    if declared_outputs is not None:
        # A concrete node declaration is the executable contract. This is
        # essential for specialized workers such as reliable-plan discovery,
        # whose sole required result is a SemanticArtifact rather than the
        # generic implementation-worker candidate/file-state pair.
        required_ports: set[str] = set()
        for raw_item in cast(list[Any], declared_outputs):
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, Any], raw_item)
            port = item.get("port")
            if item.get("required") is True and isinstance(port, str):
                required_ports.add(port)
    else:
        required_ports = {port.name for port in contract.output_ports.values() if port.required}
    if not required_ports:
        return None

    raw_records = request.payload.get("output_records") if request.payload is not None else None
    if not isinstance(raw_records, list):
        raw_records = []
    produced_ports = {
        canonical_port
        for raw_record in cast(list[Any], raw_records)
        if isinstance(raw_record, dict)
        for canonical_port in [
            _output_record_contract_port(
                contract,
                cast(dict[str, Any], raw_record),
                declared_outputs=cast(list[object], declared_outputs),
            )
        ]
        if canonical_port is not None
    }
    missing = sorted(required_ports - produced_ports)
    if missing:
        return f"node completion missing required output record ports: {', '.join(missing)}"
    return None


def _typed_declared_outputs(value: object) -> list[dict[str, Any]] | None:
    """Return well-formed concrete output declarations when a node has them."""
    if not isinstance(value, list):
        return None
    return [
        cast(dict[str, Any], raw_output)
        for raw_output in cast(list[object], value)
        if isinstance(raw_output, dict)
    ]


def _output_record_contract_port(
    contract: Any,
    record_payload: dict[str, Any],
    *,
    declared_outputs: list[object] | None = None,
) -> str | None:
    record_payload = dict(record_payload)
    if record_payload.get("record_kind") == "file_state":
        record_payload.setdefault("port", "file_state")
    if record_payload.get("record_kind") == "verification":
        record_payload.setdefault("port", "verification_report")
    port = record_payload.get("port")
    if not isinstance(port, str):
        return None
    if declared_outputs is not None:
        concrete_ports: set[str] = set()
        strict_semantic_ports = False
        for raw_item in declared_outputs:
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, Any], raw_item)
            declared_port = item.get("port")
            if isinstance(declared_port, str):
                concrete_ports.add(declared_port)
            strict_semantic_ports = strict_semantic_ports or (
                item.get("schema") == "SemanticArtifact"
                or item.get("record_type") == "semantic_artifact"
            )
        if port in concrete_ports:
            return port
        if strict_semantic_ports:
            return None
    if output_port_contract(contract, port) is None:
        return None
    return port


def _accepted_verification_record_events(
    projection: GraphProjection,
    request: CallbackRequest,
    expected_producer_node_id: str,
    record_payload: dict[str, Any],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    candidate_id = _candidate_id_from_payload(record_payload)
    if candidate_id is None:
        return []
    if not _candidate_is_bound_to_verifier(projection, expected_producer_node_id, candidate_id):
        return []

    _add_evaluated_record_citations(record_payload, projection, expected_producer_node_id)
    try:
        record = _parse_verification_report_record(record_payload)
    except ValueError:
        return []
    payload = record.model_dump(mode="json")
    outcome = record.outcome
    event_type = "verification_passed" if outcome == "passed" else "verification_failed"
    task_region_id = node_task_regions_view(projection).get(expected_producer_node_id)
    evidence = payload.get("evidence")
    evidence_rows: list[dict[str, Any]] = []
    if isinstance(evidence, dict):
        evidence_rows.append(dict(cast(dict[str, Any], evidence)))
    event_payload: dict[str, Any] = {
        "node_id": request.node_id,
        "verifier_node_id": expected_producer_node_id,
        "candidate_id": candidate_id,
        "outcome": outcome,
        "record_id": record.record_id,
        "evidence": evidence_rows,
        "value": payload.get("value"),
    }
    if task_region_id is not None:
        event_payload["task_region_id"] = task_region_id
    output = [
        make_event("output_record_accepted", payload),
        make_event(event_type, event_payload),
    ]
    output.extend(
        _input_bound_events_for_record(
            projection,
            record.producer_node_id,
            record.port,
            record.record_id,
            payload,
            make_event,
        )
    )
    return output


def _candidate_is_bound_to_verifier(
    projection: GraphProjection,
    verifier_node_id: str,
    candidate_id: str,
) -> bool:
    bindings = input_bindings_for_node_view(projection, verifier_node_id)
    candidate_ports = ["candidate_under_test", "candidate", "semantic_artifact"]
    candidate_ports.extend(port for port in bindings if port.startswith("verification_report_"))
    bound_ids = {
        record_id
        for port in candidate_ports
        if (binding := bindings.get(port)) is not None
        for record_id in binding.record_ids
    }
    node = node_payload_view(projection, verifier_node_id) or {}
    if node.get("semantic_stage") == "final_audit":
        bound_ids.update(
            _evaluated_record_citations(projection, verifier_node_id).get(
                "candidate_record_ids", []
            )
        )
    # A logical ID may also be the immutable ID of a different candidate.
    # In that case the alias cannot identify the bound record unambiguously;
    # the verifier must name its exact bound record instead.
    named_record = output_record_payload_view(projection, candidate_id)
    if isinstance(named_record, CandidateRecord) and candidate_id not in bound_ids:
        return False
    matching = [
        record_id
        for record_id in bound_ids
        if record_id == candidate_id
        or (
            isinstance(record := output_record_payload_view(projection, record_id), CandidateRecord)
            and record.candidate_id == candidate_id
        )
    ]
    return len(matching) == 1


def _candidate_id_from_payload(payload: dict[str, Any] | FileStateRecord) -> str | None:
    if isinstance(payload, FileStateRecord):
        return payload.candidate_id
    candidate_id = payload.get("candidate_id")
    if isinstance(candidate_id, str):
        return candidate_id
    membership = payload.get("membership")
    if isinstance(membership, dict):
        value = cast(dict[str, Any], membership).get("candidate_id")
        if isinstance(value, str):
            return value
    return None


def is_incomplete_candidate_payload(payload: dict[str, Any]) -> bool:
    value = payload.get("value")
    return (
        payload.get("port") == "candidate"
        and isinstance(value, dict)
        and cast(dict[str, Any], value).get("status") == "incomplete"
    )


def is_check_result_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "check_result"
        or payload.get("port") == "check_result"
        or payload.get("record_kind") == "check_result"
    )


def is_verification_report_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_kind") == "verification"
        or payload.get("record_type") == "verification_report"
        or payload.get("port") in {"verification_report", "verification_result"}
        or payload.get("schema") == "VerificationReport"
    )


def _verification_report_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output["record_kind"] = "verification"
    output["record_type"] = "verification_report"
    output["port"] = "verification_report"
    output["schema"] = "VerificationReport"
    raw_value = output.get("value")
    value = dict(cast(dict[str, Any], raw_value)) if isinstance(raw_value, dict) else {}
    raw_outcome = (
        output.get("outcome")
        or output.get("verdict")
        or value.get("outcome")
        or value.get("verdict")
    )
    if raw_outcome in {"passed", "pass"}:
        output["outcome"] = "passed"
        value["outcome"] = "passed"
    elif raw_outcome in {"failed", "fail"}:
        output["outcome"] = "failed"
        value["outcome"] = "failed"
    for key in ("grades", "reason"):
        if key in output:
            value.setdefault(key, output.pop(key))
    output.pop("verdict", None)
    value.pop("verdict", None)
    output["value"] = value
    return output


def _parse_verification_report_record(payload: dict[str, Any]) -> VerificationReportRecord:
    return VerificationReportRecord.model_validate(payload)


def _check_result_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output.setdefault("record_type", "check_result")
    return output


def _is_candidate_record_payload(payload: dict[str, Any]) -> bool:
    return payload.get("record_type") == "candidate" or payload.get("port") == "candidate"


def _candidate_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output.setdefault("record_type", "candidate")
    record_id = output.get("record_id")
    if isinstance(record_id, str) and record_id:
        output.setdefault("candidate_id", record_id)
    return output


def _candidate_supersession_conflict(
    projection: GraphProjection,
    producer: dict[str, Any],
    payload: dict[str, Any],
    index: int,
) -> str | None:
    supplied: list[str] = []
    singular = payload.get("supersedes_task_region_id")
    if singular is not None:
        if not isinstance(singular, str):
            return f"candidate record at index {index} has invalid supersession region"
        supplied.append(singular)
    plural = payload.get("supersedes_task_region_ids")
    if plural is not None:
        if not isinstance(plural, list) or not all(
            isinstance(item, str) for item in cast(list[Any], plural)
        ):
            return f"candidate record at index {index} has invalid supersession regions"
        supplied.extend(cast(list[str], plural))
    if not supplied:
        return None
    expected = correction_superseded_task_region_id(projection, producer)
    if expected is None or set(supplied) != {expected}:
        return (
            f"candidate record at index {index} supersession is not proven by its "
            "failed-verification correction lineage"
        )
    return None


def _is_gap_classification_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") in GAP_CLASSIFICATION_PORTS
        or payload.get("port") in GAP_CLASSIFICATION_PORTS
    )


def _gap_classification_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    port = output.get("port")
    if isinstance(port, str):
        output.setdefault("record_type", port)
    return output


def _is_analysis_summary_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "analysis_summary"
        or payload.get("port") in ANALYSIS_SUMMARY_PORTS
    )


def _analysis_summary_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output.setdefault("record_type", "analysis_summary")
    return output


def _is_graph_patch_proposal_record_payload(payload: dict[str, Any]) -> bool:
    return (
        payload.get("record_type") == "graph_patch_proposal"
        or payload.get("port") in GRAPH_PATCH_PROPOSAL_PORTS
    )


def _graph_patch_proposal_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output.setdefault("record_type", "graph_patch_proposal")
    return output


def _is_artifact_reference_record_payload(payload: dict[str, Any]) -> bool:
    return payload.get("record_type") == "artifact_reference" or payload.get("port") in {
        "artifact_reference",
        "artifact",
    }


def _artifact_reference_record_payload_for_validation(
    payload: dict[str, Any],
    expected_producer_node_id: str,
) -> dict[str, Any]:
    output = dict(payload)
    output.setdefault("producer_node_id", expected_producer_node_id)
    output.setdefault("record_kind", "graph_record")
    output.setdefault("record_type", "artifact_reference")
    output.setdefault("schema", "ArtifactReference")
    output.setdefault("port", "artifact_reference")
    return output


def _is_semantic_schema_declaration_payload(payload: dict[str, Any]) -> bool:
    return payload.get("record_type") == "semantic_schema_declaration"


def _is_semantic_artifact_payload(payload: dict[str, Any]) -> bool:
    return payload.get("record_type") == "semantic_artifact"


def _semantic_declaration_authority_error(
    declaration: SemanticSchemaDeclarationRecord,
    node_kind: str,
    node_role: str | None,
) -> str | None:
    authority = declaration.value.authority
    if authority == "routine_snapshot" and not (
        node_kind in {"artifact", "routine_snapshot"} and node_role == "routine_snapshot"
    ):
        return "routine_snapshot semantic schemas must be produced by the routine snapshot"
    if authority == "planner_amendment" and not (node_kind == "planner" and node_role == "planner"):
        return "planner semantic schema amendments must be produced by an authorized planner"
    return None


def _semantic_artifact_authority_error(
    artifact: SemanticArtifactRecord,
    node_kind: str,
    node_role: str | None,
    projection: GraphProjection,
) -> str | None:
    """Require planner authority and accepted, verified lineage for amendments."""
    if artifact.value.semantic_role != "plan_amendment":
        return None
    if node_kind != "planner" or node_role not in {"planner", "gap_planner"}:
        return "plan amendments must be produced by an authorized planner"
    content = artifact.value.content
    if content is None:
        return "plan amendment authority requires inline lineage content"
    plan_record_id = content.get("amends_plan_record_id")
    if not isinstance(plan_record_id, str):
        return "plan amendment must identify its exact source plan record"
    records = output_record_payloads_view(projection)
    plan = records.get(plan_record_id)
    if not isinstance(plan, SemanticArtifactRecord) or plan.value.authority_status != "accepted":
        return "plan amendment source must be an accepted semantic plan artifact"
    provenance = artifact.value.provenance
    if plan_record_id not in artifact.value.source_record_ids or (
        provenance.get("source_plan_record_id") != plan_record_id
    ):
        return "plan amendment must preserve exact source-plan lineage and provenance"
    verification_ids = [
        record.record_id
        for record in records.values()
        if isinstance(record, VerificationReportRecord)
        and record.outcome == "passed"
        and plan_record_id in record.evaluated_record_ids
    ]
    cited_verification_id = provenance.get("plan_verification_record_id")
    if (
        not isinstance(cited_verification_id, str)
        or cited_verification_id not in verification_ids
        or cited_verification_id not in artifact.value.source_record_ids
    ):
        return "plan amendment must cite the exact passing verification of its source plan"
    return None


def _same_callback_file_state_records(
    raw_records: list[Any],
    expected_producer_node_id: str,
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for raw_record in raw_records:
        if not isinstance(raw_record, dict):
            continue
        record_payload = dict(cast(dict[str, Any], raw_record))
        if (
            record_payload.get("record_kind") != "file_state"
            and record_payload.get("port") != "file_state"
        ):
            continue
        producer_node_id = record_payload.get("producer_node_id", expected_producer_node_id)
        if producer_node_id != expected_producer_node_id:
            continue
        record_id = record_payload.get("record_id")
        if not isinstance(record_id, str) or not record_id:
            continue
        output.append(record_payload)
    return output


def _file_state_record_ids_for_candidate(
    candidate_payload: dict[str, Any],
    file_state_records: list[dict[str, Any]],
) -> list[str]:
    candidate_id = _candidate_id_from_payload(candidate_payload)
    output: list[str] = []
    for record in file_state_records:
        record_candidate_id = _candidate_id_from_payload(record)
        if (
            candidate_id is not None
            and record_candidate_id is not None
            and record_candidate_id != candidate_id
        ):
            continue
        record_id = record.get("record_id")
        if isinstance(record_id, str):
            output.append(record_id)
    return _unique_record_ids(output)


def _candidate_file_state_citation_conflict(
    record_payload: dict[str, Any],
    expected_file_state_ids: list[str],
    index: int,
) -> str | None:
    if not expected_file_state_ids:
        return None
    conflict = _explicit_record_ids_conflict(
        record_payload,
        "file_state_record_ids",
        expected_file_state_ids,
    )
    if conflict is not None:
        return f"output record at index {index} {conflict}"
    file_state_record_id = record_payload.get("file_state_record_id")
    if file_state_record_id is not None:
        if (
            not isinstance(file_state_record_id, str)
            or [file_state_record_id] != expected_file_state_ids
        ):
            return (
                "output record at index "
                f"{index} file_state_record_id does not match same-callback file-state records: "
                f"{file_state_record_id}"
            )
    return None


def _add_candidate_file_state_citations(
    record_payload: dict[str, Any],
    file_state_record_ids: list[str],
) -> None:
    if not file_state_record_ids:
        return
    citations = {"file_state_record_ids": file_state_record_ids}
    record_payload.setdefault("file_state_record_ids", list(file_state_record_ids))
    if len(file_state_record_ids) == 1:
        record_payload.setdefault("file_state_record_id", file_state_record_ids[0])
    _merge_record_citations(record_payload, "value", citations)
    _merge_record_citations(record_payload, "provenance", citations)


def _evaluated_record_citation_conflict(
    projection: GraphProjection,
    node_id: str,
    record_payload: dict[str, Any],
    index: int,
) -> str | None:
    try:
        citations = _evaluated_record_citations(projection, node_id)
    except EvidenceClosureError as exc:
        return f"output record at index {index} has invalid evidence closure: {exc}"
    for field in ("candidate_record_ids", "file_state_record_ids", "evaluated_record_ids"):
        expected = citations.get(field)
        if expected is None:
            continue
        conflict = _explicit_record_ids_conflict(record_payload, field, expected)
        if conflict is not None:
            return f"output record at index {index} {conflict}"
    candidate_record_id = record_payload.get("candidate_record_id")
    expected_candidates = citations.get("candidate_record_ids")
    if candidate_record_id is not None and expected_candidates is not None:
        if not isinstance(candidate_record_id, str) or [candidate_record_id] != expected_candidates:
            return (
                "output record at index "
                f"{index} candidate_record_id does not match bound candidate records: "
                f"{candidate_record_id}"
            )
    return None


def _explicit_record_ids_conflict(
    record_payload: dict[str, Any],
    field: str,
    expected: list[str],
) -> str | None:
    candidates: list[tuple[str, Any]] = [(field, record_payload.get(field))]
    value = record_payload.get("value")
    if isinstance(value, dict):
        candidates.append((f"value.{field}", cast(dict[str, Any], value).get(field)))
    evidence = record_payload.get("evidence")
    if isinstance(evidence, dict):
        candidates.append((f"evidence.{field}", cast(dict[str, Any], evidence).get(field)))
    provenance = record_payload.get("provenance")
    if isinstance(provenance, dict):
        candidates.append((f"provenance.{field}", cast(dict[str, Any], provenance).get(field)))

    for path, value in candidates:
        if value is None:
            continue
        if not isinstance(value, list):
            return f"{path} must be a list of record IDs"
        record_ids = [
            record_id for record_id in cast(list[Any], value) if isinstance(record_id, str)
        ]
        if record_ids != expected:
            return f"{path} does not match bound records: {record_ids} != {expected}"
    return None


def _add_evaluated_record_citations(
    record_payload: dict[str, Any],
    projection: GraphProjection,
    node_id: str,
) -> None:
    citations = _evaluated_record_citations(projection, node_id)
    if not citations:
        return
    verification_report = is_verification_report_record_payload(record_payload)
    for key, value in citations.items():
        if key == "verification_report_record_ids" and verification_report:
            continue
        record_payload.setdefault(key, list(value))
    candidate_ids = citations.get("candidate_record_ids")
    if candidate_ids is not None and len(candidate_ids) == 1:
        record_payload.setdefault("candidate_record_id", candidate_ids[0])
    _merge_record_citations(record_payload, "provenance", citations)
    if verification_report:
        _merge_record_citations(record_payload, "evidence", citations)
    if is_check_result_record_payload(record_payload):
        _merge_record_citations(record_payload, "value", citations)


def _merge_record_citations(
    record_payload: dict[str, Any],
    field: str,
    citations: dict[str, list[str]],
) -> None:
    existing = record_payload.get(field)
    if existing is None:
        record_payload[field] = {key: list(value) for key, value in citations.items()}
        return
    if not isinstance(existing, dict):
        return
    merged = dict(cast(dict[str, Any], existing))
    for key, value in citations.items():
        merged.setdefault(key, list(value))
    record_payload[field] = merged


def _evaluated_record_citations(
    projection: GraphProjection,
    node_id: str,
) -> dict[str, list[str]]:
    node = node_payload_view(projection, node_id) or {}
    if node.get("kind") == "verifier":
        applicability = resolve_decision_applicability(projection, node_id)
        if applicability is not None and applicability.family == "verification_decision":
            return verification_decision_citations(projection, node_id)
    # Legacy callbacks keep their historical transitive citation contract.
    consumer = "check" if node.get("kind") == "check" else "verifier"
    return evidence_closure_for_node(projection, node_id, consumer=consumer).citations()


def _unique_record_ids(record_ids: list[str]) -> list[str]:
    output: list[str] = []
    for record_id in record_ids:
        if record_id not in output:
            output.append(record_id)
    return output


def _input_bound_events_for_record(
    projection: GraphProjection,
    producer_node_id: str,
    port: str,
    record_id: str,
    record_payload: dict[str, Any],
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    output: list[EventEnvelope] = []
    if is_incomplete_candidate_payload(record_payload):
        # An incomplete candidate keeps the worker's work for its next revision;
        # it is not a deliverable, so no evaluator may bind it.
        return output
    # Output records are facts produced by the leased node. Edges are the only
    # authority for routing those facts into downstream required inputs.
    for edge in edges_view(projection).values():
        if edge.dependency_type != "input_binding":
            continue
        if not _projection_edge_accepts_producer(projection, edge, producer_node_id):
            continue
        if edge.from_port != port:
            continue
        if not record_selector_matches(edge.accepted_record_selector, record_payload):
            continue
        if suppress_unit_failure_binding(
            projection, producer_node_id, edge.to_node_id, record_payload
        ):
            continue
        if suppress_unaccepted_unit_binding(
            projection, producer_node_id, edge.to_node_id, record_payload
        ):
            continue
        edge_id = edge.edge_id
        to_node_id = edge.to_node_id
        to_port = edge.to_port
        existing_ids = _existing_bound_record_ids(projection, to_node_id, to_port)
        target_port = _target_port_contract_for_edge(projection, edge)
        policy = binding_policy(edge.binding_policy, target_port)
        next_ids = merge_bound_record_ids(
            policy,
            existing_ids,
            [record_id],
            supersedes_record_id=record_payload.get("supersedes_record_id"),
        )
        if next_ids == existing_ids and existing_ids:
            continue
        binding_payload: dict[str, Any] = {
            "edge_id": edge_id,
            "to_node_id": to_node_id,
            "to_port": to_port,
            "record_ids": next_ids,
            "bound_at_position": 0,
        }
        if policy != "bind_first" or isinstance(edge.binding_policy, str):
            binding_payload["binding_policy"] = policy
        supersedes_record_id = record_payload.get("supersedes_record_id")
        if isinstance(supersedes_record_id, str):
            binding_payload["supersedes_record_id"] = supersedes_record_id
        output.append(
            make_event(
                "input_bound",
                binding_payload,
            )
        )
    return output


def _existing_bound_record_ids(
    projection: GraphProjection,
    to_node_id: str,
    to_port: str,
) -> list[str]:
    binding = input_bindings_for_node_view(projection, to_node_id).get(to_port)
    if binding is None:
        return []
    return list(binding.record_ids)


def _target_port_contract_for_edge(
    projection: GraphProjection,
    edge: EdgeProjection,
) -> PortContract | None:
    to_node_id = edge.to_node_id
    to_port = edge.to_port
    target_kind = node_kinds_view(projection).get(to_node_id)
    if target_kind is None:
        return None
    target_role = node_roles_view(projection).get(to_node_id)
    target_contract = DEFAULT_NODE_CONTRACTS.contract_for(target_kind, target_role)
    if target_contract is None:
        return None
    return input_port_contract(target_contract, to_port)


def session_carryover_record_id(projection: GraphProjection, node_id: str) -> str | None:
    binding = input_bindings_for_node_view(projection, node_id).get("session_carryover")
    if binding is None:
        return None
    if not binding.record_ids:
        return None
    return binding.record_ids[0]


def _planner_session_state_event(
    projection: GraphProjection,
    node_id: str,
    state: str,
    lease_generation: int,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> EventEnvelope | None:
    if not is_chain_planner(projection, node_id):
        return None
    session_id = planner_sessions_view(projection).get(node_id)
    if not isinstance(session_id, str):
        return None
    payload = PlannerSessionStateChangedPayload.model_validate(
        {
            "session_id": session_id,
            "state": state,
            "node_id": node_id,
            "lease_generation": lease_generation,
            "carryover_record_id": session_carryover_record_id(projection, node_id),
        }
    )
    return make_event(
        "session_state_changed",
        payload.model_dump(mode="json", exclude_none=False),
    )


def is_chain_planner(projection: GraphProjection, node_id: str) -> bool:
    return (
        node_kinds_view(projection).get(node_id) == "planner"
        and node_roles_view(projection).get(node_id) == "planner"
    )


def _apply_acknowledge_start(
    projection: GraphProjection,
    payload: AcknowledgeStartCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    node_id = payload.node_id
    lease_id = payload.lease_id
    lease_generation = payload.lease_generation
    execution_id = payload.execution_id

    lease = leases_view(projection).get(lease_id)
    if lease is None:
        return [command_rejected(make_event, "acknowledge_start", "unknown lease")]
    if lease.state != "active":
        return [command_rejected(make_event, "acknowledge_start", "lease not active")]
    if lease.node_id != node_id:
        return [command_rejected(make_event, "acknowledge_start", "node_incompatible")]
    if lease.generation != lease_generation:
        return [command_rejected(make_event, "acknowledge_start", "generation_incompatible")]
    lease_execution_id = lease.execution_id
    if isinstance(lease_execution_id, str) and lease_execution_id != execution_id:
        return [command_rejected(make_event, "acknowledge_start", "execution_incompatible")]

    event_payload: dict[str, Any] = {
        "node_id": node_id,
        "new_state": "running",
        "trigger": "runtime_start_acknowledged",
    }
    if payload.prompt_summary is not None:
        event_payload["prompt_summary"] = payload.prompt_summary

    return [make_event("node_state_changed", event_payload)]


def _apply_raise_appeal(
    projection: GraphProjection,
    payload: RaiseAppealCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    id_gen: IdGenerator,
) -> list[EventEnvelope]:
    oversight_node_id = payload.oversight_node_id or id_gen.next_id("oversight")
    return [
        make_event(
            "appeal_opened",
            AppealOpenedPayload.model_validate(
                {
                    "node_id": payload.appeal_node_id or id_gen.next_id("appeal"),
                    "appealed_node_id": payload.node_id,
                    "candidate_id": payload.candidate_id,
                    "task_region_id": payload.task_region_id,
                    "appeal_type": payload.appeal_type,
                    "lease_id": payload.lease_id,
                }
            ).model_dump(mode="json"),
        ),
        node_created_event(
            projection,
            make_event,
            {
                "node_id": oversight_node_id,
                "kind": "oversight",
                "role": "oversight",
                "state": "planned",
                "task_region_id": payload.task_region_id,
                "attempt_number": 1,
                "max_attempts": DEFAULT_OVERSIGHT_MAX_ATTEMPTS,
                "objective": "Produce a bounded recovery decision for the opened appeal.",
                "outputs": [
                    {
                        "port": "recovery_plan",
                        "direction": "output",
                        "schema": "RecoveryPlan",
                        "required": True,
                    }
                ],
            },
        ),
    ]


def _apply_record_decision(
    projection: GraphProjection,
    payload: RecordDecisionCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
    actor: Actor | None,
) -> list[EventEnvelope]:
    decision_type = payload.decision_type
    node_id = payload.node_id
    if not _node_exists(projection, node_id):
        return [command_rejected(make_event, "record_decision", f"unknown target node: {node_id}")]

    node_kind = node_kinds_view(projection).get(node_id)
    if node_kind not in DECISION_NODE_KINDS[decision_type]:
        expected = " or ".join(sorted(DECISION_NODE_KINDS[decision_type]))
        return [
            command_rejected(
                make_event,
                "record_decision",
                f"{decision_type} decisions require {expected} target",
            )
        ]

    node_state = node_states_view(projection).get(node_id)
    if node_state in {"completed", "failed", "cancelled", "retired"}:
        return [
            command_rejected(make_event, "record_decision", f"terminal target node: {node_state}")
        ]

    run_state = query_run_state(projection)
    if run_state in {"cancelled", "failed", "completed"}:
        return [command_rejected(make_event, "record_decision", f"terminal run: {run_state}")]

    event_payload: dict[str, Any] = {
        "decision_type": decision_type,
        "node_id": node_id,
        "decision": payload.decision,
        "decider": (
            payload.decider.model_dump(mode="json", include={"kind", "id"}, exclude_none=True)
            if isinstance(payload.decider, Actor)
            else payload.decider
        ),
        "scope": payload.scope,
        "expires_at": payload.expires_at,
        "reason": payload.reason,
        "record_id": payload.record_id,
    }
    event_payload = {key: value for key, value in event_payload.items() if value is not None}
    task_region_id = node_task_regions_view(projection).get(node_id)
    if task_region_id is not None:
        event_payload.setdefault("task_region_id", task_region_id)

    if decision_type == "approval":
        event_type = "approval_decision_recorded"
    elif decision_type == "authority":
        event_type = "authority_decision_recorded"
    else:
        event_type = "oversight_decision_recorded"
    payload_model = {
        "approval_decision_recorded": ApprovalDecisionRecordedPayload,
        "authority_decision_recorded": AuthorityDecisionRecordedPayload,
        "oversight_decision_recorded": OversightDecisionRecordedPayload,
    }[event_type]
    decision_event = make_event(
        event_type, payload_model.model_validate(event_payload).model_dump(mode="json")
    )
    if actor is not None and actor.kind == ActorKind.HUMAN:
        decision_event = decision_event.model_copy(update={"actor": actor})
    output = [decision_event]
    # Deferral records the operator's current disposition while leaving the
    # request open for a later decision. It has no output record and does not
    # release any lease because the node has not reached a terminal state.
    if payload.decision == "deferred":
        return output
    if decision_type == "approval" and payload.decision == "rejected":
        output.append(
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": f"{event_type}_rejected",
                },
            )
        )
        output.extend(_release_active_node_leases(projection, node_id, make_event))
        return output
    if decision_type == "oversight" and payload.decision == "rejected":
        output.append(
            make_event(
                "node_state_changed",
                {
                    "node_id": node_id,
                    "new_state": "failed",
                    "trigger": f"{event_type}_rejected",
                },
            )
        )
        output.extend(_release_active_node_leases(projection, node_id, make_event))
        return output
    try:
        decision_record = _decision_output_record(projection, node_id, event_payload, decision_type)
    except ValueError as exc:
        return [
            command_rejected(
                make_event,
                "record_decision",
                safe_exception_reason(
                    exc,
                    code="invalid_decision_record",
                    message="invalid decision record",
                ),
            )
        ]
    if decision_record is not None:
        output.append(make_event("output_record_accepted", decision_record))
        output.extend(
            _input_bound_events_for_record(
                projection,
                node_id,
                str(decision_record["port"]),
                str(decision_record["record_id"]),
                decision_record,
                make_event,
            )
        )
    output.append(
        make_event(
            "node_state_changed",
            {
                "node_id": node_id,
                "new_state": "completed",
                "trigger": f"{event_type}_accepted",
            },
        )
    )
    output.extend(_release_active_node_leases(projection, node_id, make_event))
    return output


def _decision_output_record(
    projection: GraphProjection,
    node_id: str,
    event_payload: dict[str, Any],
    decision_type: Any,
) -> dict[str, Any] | None:
    node_kind = node_kinds_view(projection).get(node_id)
    if decision_type == "authority" or node_kind == "authority_request":
        record_type = "authority_decision"
        port = "authority_decision"
        schema = "AuthorityDecision"
    elif decision_type == "approval" or node_kind in {"gate", "human_gate"}:
        record_type = "decision_record"
        port = "decision_record"
        schema = "DecisionRecord"
    else:
        return None
    record_id = event_payload.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        record_id = f"{record_type}-{node_id}"
    value = {
        "decision": event_payload.get("decision"),
        "decision_type": decision_type,
        "decider": event_payload.get("decider"),
        "scope": event_payload.get("scope"),
        "expires_at": event_payload.get("expires_at"),
        "reason": event_payload.get("reason"),
    }
    record_payload = {
        "record_id": record_id,
        "record_kind": "output",
        "record_type": record_type,
        "producer_node_id": node_id,
        "port": port,
        "schema": schema,
        "value": {key: entry for key, entry in value.items() if entry is not None},
    }
    if record_type == "authority_decision":
        return AuthorityDecisionRecord.model_validate(record_payload).model_dump(mode="json")
    return DecisionRecord.model_validate(record_payload).model_dump(mode="json")


def _apply_record_requirement_revision(
    payload: RecordRequirementRevisionCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    event_payload = RequirementRevisionPayload.model_validate(
        {
            "requirement_id": payload.requirement_id,
            "version_id": payload.version_id,
            "classification": payload.classification,
            "requires_authority": payload.requires_authority,
            "validation_strengthening": payload.validation_strengthening,
            "active": payload.active,
            "previous_version_id": payload.previous_version_id,
            "revision_index": payload.revision_index,
            "authority_required_reason": payload.authority_required_reason,
            "revision_id": payload.revision_id,
            "proposal_id": payload.proposal_id,
            "patch_id": payload.patch_id,
            "node_id": payload.node_id,
            "requirement": payload.requirement,
        }
    ).model_dump(mode="json")
    return [make_event("requirement_revision_recorded", event_payload)]


def _apply_record_support_evidence(
    projection: GraphProjection,
    payload: RecordSupportEvidenceCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    requirement_id = payload.requirement_id
    requirement_version_id = payload.requirement_version_id
    if requirement_version_id is None:
        requirement_version_id = active_requirement_versions_view(projection).get(requirement_id)
    if not isinstance(requirement_version_id, str) or not requirement_version_id:
        return [
            command_rejected(
                make_event,
                "record_support_evidence",
                f"unknown active requirement version: {requirement_id}",
            )
        ]

    event_payload = SupportEvidencePayload.model_validate(
        {
            "support_id": payload.support_id,
            "evidence_id": payload.evidence_id,
            "requirement_id": payload.requirement_id,
            "requirement_version_id": requirement_version_id,
            "status": payload.status,
            "stale_reason": payload.stale_reason,
            "confidence": payload.confidence,
        }
    ).model_dump(mode="json")
    return [make_event("support_evidence_recorded", event_payload)]


def _node_exists(projection: GraphProjection, node_id: str) -> bool:
    return node_id in node_states_view(projection) or node_id in node_kinds_view(projection)


def _projection_edge_accepts_producer(
    projection: GraphProjection,
    edge: EdgeProjection,
    producer_node_id: str,
) -> bool:
    if edge.from_node_id == producer_node_id:
        return True
    if edge.from_node_id != "*":
        return False
    if edge.from_node_kind is not None and (
        node_kinds_view(projection).get(producer_node_id) != edge.from_node_kind
    ):
        return False
    if edge.from_node_role is not None and (
        node_roles_view(projection).get(producer_node_id) != edge.from_node_role
    ):
        return False
    return True


def _callback_payload(payload: SubmitCallbackCommand) -> dict[str, Any] | None:
    if payload.payload is not None:
        return payload.payload
    if payload.payload_hash is not None:
        return {"payload_hash": payload.payload_hash}
    return None


def _canonical_external_callback_payload(
    payload: dict[str, Any] | None,
    expected_producer_node_id: str,
) -> dict[str, Any] | None:
    if payload is None:
        return None
    canonical = dict(payload)
    records = canonical.get("output_records")
    if not isinstance(records, list):
        return canonical
    canonical_records: list[Any] = []
    for record in cast(list[Any], records):
        if isinstance(record, dict):
            typed_record = cast(dict[str, Any], record)
            if is_verification_report_record_payload(typed_record):
                record = _verification_report_record_payload_for_validation(
                    typed_record,
                    expected_producer_node_id,
                )
        canonical_records.append(record)
    canonical["output_records"] = canonical_records
    return canonical


def claim_from_dict(claim: Any) -> ResourceClaim:
    claim_payload = resource_claim_payload(claim)
    mode = str(claim_payload.get("mode", "read"))
    scope = str(claim_payload.get("scope", "repo"))
    paths = (
        [str(path) for path in claim_payload.get("paths", [])]
        if isinstance(claim_payload.get("paths"), list)
        else []
    )
    # Self-healing normalization (also applied on replay of historic events): planners
    # sometimes put a repo-relative path prefix directly in `scope` instead of the
    # canonical scope="repo" + paths=[...] shape. For read/write claims (the only modes
    # whose scheduling/authority semantics key off `scope == "repo"`), fold a
    # path-shaped scope into `paths` so both the scheduler-conflict check and the
    # write-authority check (`_claim_is_repo_write`) see identical, correct semantics.
    # external/graph_write/review_write claims use `scope` for other purposes (or not at
    # all) and are left untouched.
    if mode in {"read", "write"} and scope not in ("repo", ""):
        if scope not in paths:
            paths = [*paths, scope]
        scope = "repo"
    return ResourceClaim(
        mode=mode,
        scope=scope,
        paths=paths,
        snapshot_id=cast(str | None, claim_payload.get("snapshot_id")),
        external_resource_key=cast(str | None, claim_payload.get("external_resource_key")),
        exclusive=bool(claim_payload.get("exclusive", False)),
    )


def resource_claim_payload(claim: Any) -> dict[str, Any]:
    if hasattr(claim, "model_dump"):
        dumped = claim.model_dump(mode="json")
        if isinstance(dumped, dict):
            return cast(dict[str, Any], dumped)
    if isinstance(claim, dict):
        return dict(cast(dict[str, Any], claim))
    return {}


def handle_submit_callback(
    invocation: CommandInvocation,
    payload: SubmitCallbackCommand,
) -> list[EventEnvelope]:
    return apply_callback_command(
        invocation.projection,
        invocation.events,
        payload,
        invocation.context.run_id,
        invocation.make_event,
    )


def handle_acknowledge_start(
    invocation: CommandInvocation,
    payload: AcknowledgeStartCommand,
) -> list[EventEnvelope]:
    return _apply_acknowledge_start(invocation.projection, payload, invocation.make_event)


def handle_raise_appeal(
    invocation: CommandInvocation,
    payload: RaiseAppealCommand,
) -> list[EventEnvelope]:
    return _apply_raise_appeal(
        invocation.projection,
        payload,
        invocation.make_event,
        invocation.id_gen,
    )


def handle_record_decision(
    invocation: CommandInvocation,
    payload: RecordDecisionCommand,
) -> list[EventEnvelope]:
    return _apply_record_decision(
        invocation.projection,
        payload,
        invocation.make_event,
        invocation.context.actor,
    )


def handle_record_node_usage(
    invocation: CommandInvocation,
    payload: RecordNodeUsageCommand,
) -> list[EventEnvelope]:
    return _apply_record_node_usage(invocation.projection, payload, invocation.make_event)


def handle_record_requirement_revision(
    invocation: CommandInvocation,
    payload: RecordRequirementRevisionCommand,
) -> list[EventEnvelope]:
    return _apply_record_requirement_revision(payload, invocation.make_event)


def handle_record_support_evidence(
    invocation: CommandInvocation,
    payload: RecordSupportEvidenceCommand,
) -> list[EventEnvelope]:
    return _apply_record_support_evidence(
        invocation.projection,
        payload,
        invocation.make_event,
    )


def _record_residue(record: dict[str, Any] | FileStateRecord) -> list[dict[str, Any]]:
    if isinstance(record, FileStateRecord):
        return [entry.model_dump(mode="json") for entry in record.residue]
    residue = record.get("residue")
    if not isinstance(residue, list):
        raw_paths = record.get("paths")
        derived_residue: list[dict[str, Any]] = []
        if isinstance(raw_paths, list):
            for raw_entry in cast(list[Any], raw_paths):
                if not isinstance(raw_entry, dict):
                    continue
                entry = cast(dict[str, Any], raw_entry)
                if (
                    entry.get("source") in {"untracked", "ignored"}
                    or entry.get("classification") == "external_artifact"
                ):
                    derived_residue.append(entry)
        residue = derived_residue
    typed_residue = cast(list[Any], residue)
    return [dict(cast(dict[str, Any], entry)) for entry in typed_residue if isinstance(entry, dict)]


def _gatekeeper_cost_payload(
    record_id: str,
    execution_id: str,
    consult_id: str,
    verdicts: list[GatekeeperVerdictRow],
    cost: GatekeeperCostCommandRow | None,
) -> dict[str, Any]:
    model_ids = sorted({verdict.model_id or "unknown" for verdict in verdicts})
    defaults = {
        "file_state_record_id": record_id,
        "execution_id": execution_id,
        "consult_id": consult_id,
        "model_id": model_ids[0] if len(model_ids) == 1 else "mixed",
        "gen_ai_usage_input_tokens": sum(verdict.gen_ai_usage_input_tokens for verdict in verdicts),
        "gen_ai_usage_output_tokens": sum(
            verdict.gen_ai_usage_output_tokens for verdict in verdicts
        ),
        "gen_ai_usage_cache_read_input_tokens": sum(
            verdict.gen_ai_usage_cache_read_input_tokens for verdict in verdicts
        ),
        "gen_ai_usage_cache_creation_input_tokens": sum(
            verdict.gen_ai_usage_cache_creation_input_tokens for verdict in verdicts
        ),
        "cost_usd": sum(verdict.cost_usd for verdict in verdicts),
        "wall_time_ms": sum(verdict.wall_time_ms for verdict in verdicts),
        "item_count": len(verdicts),
    }
    overrides = (
        {
            key: value
            for key, value in {
                "model_id": cost.model_id,
                "gen_ai_usage_input_tokens": cost.gen_ai_usage_input_tokens,
                "gen_ai_usage_output_tokens": cost.gen_ai_usage_output_tokens,
                "gen_ai_usage_cache_read_input_tokens": cost.gen_ai_usage_cache_read_input_tokens,
                "gen_ai_usage_cache_creation_input_tokens": cost.gen_ai_usage_cache_creation_input_tokens,
                "cost_usd": cost.cost_usd,
                "wall_time_ms": cost.wall_time_ms,
            }.items()
            if value is not None
        }
        if cost is not None
        else {}
    )
    return GatekeeperCostRecordedPayload.model_validate({**defaults, **overrides}).model_dump(
        mode="json"
    )


def apply_record_gatekeeper_verdicts(
    projection: GraphProjection,
    payload: RecordGatekeeperVerdictsCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    record_id = payload.file_state_record_id
    record = file_state_records_view(projection).get(record_id)
    if record is None:
        return [
            command_rejected(
                make_event,
                "record_gatekeeper_verdicts",
                f"unknown file_state record: {record_id}",
            )
        ]

    unresolved_paths = {
        str(entry["path"])
        for entry in _record_residue(record)
        if isinstance(entry.get("path"), str) and entry.get("needs_gatekeeper") is True
    }
    accepted: list[GatekeeperVerdictRow] = []
    seen_paths: set[str] = set()
    for verdict in payload.verdicts:
        path = verdict.path
        if path in seen_paths:
            return [
                command_rejected(
                    make_event,
                    "record_gatekeeper_verdicts",
                    f"duplicate verdict path: {path}",
                )
            ]
        seen_paths.add(path)
        if path not in unresolved_paths:
            return [
                command_rejected(
                    make_event,
                    "record_gatekeeper_verdicts",
                    f"path is not unresolved residue: {path}",
                )
            ]
        accepted.append(
            GatekeeperVerdictRow(
                path=path,
                classification=verdict.classification,
                confidence=verdict.confidence,
                rationale=verdict.rationale,
                model_id=verdict.model_id or payload.model_id or "unknown",
                gen_ai_usage_input_tokens=verdict.gen_ai_usage_input_tokens,
                gen_ai_usage_output_tokens=verdict.gen_ai_usage_output_tokens,
                gen_ai_usage_cache_read_input_tokens=verdict.gen_ai_usage_cache_read_input_tokens,
                gen_ai_usage_cache_creation_input_tokens=verdict.gen_ai_usage_cache_creation_input_tokens,
                cost_usd=verdict.cost_usd,
                wall_time_ms=verdict.wall_time_ms,
            )
        )

    cost_payload = _gatekeeper_cost_payload(
        record_id, payload.execution_id, payload.consult_id, accepted, payload.cost
    )
    events = [
        make_event(
            "gatekeeper_verdict_recorded",
            {
                "file_state_record_id": record_id,
                "execution_id": payload.execution_id,
                "producer_node_id": record.producer_node_id,
                "verdicts": [verdict.model_dump(mode="json") for verdict in accepted],
                "resolved_count": len(accepted),
            },
        )
    ]
    secret_paths = [verdict.path for verdict in accepted if verdict.classification == "secret"]
    if secret_paths:
        events.append(
            make_event(
                "cleanup_requested",
                CleanupRequestedPayload.model_validate(
                    {
                        "cleanup_id": f"{record_id}:gatekeeper-secret",
                        "file_state_record_id": record_id,
                        "snapshot_id": record.snapshot_id,
                        "paths": secret_paths,
                        "authority": "gatekeeper",
                        "reason": "gatekeeper_classified_secret_after_snapshot",
                        "execution_id": payload.execution_id,
                        "producer_node_id": record.producer_node_id,
                    }
                ).model_dump(mode="json"),
            )
        )
    events.append(make_event("gatekeeper_cost_recorded", cost_payload))
    return events


def _cleanup_requested_event(
    projection: GraphProjection,
    cleanup_id: str,
) -> CleanupRequestedProjection | None:
    return cleanup_requested_events_view(projection).get(cleanup_id)


def _cleanup_applied_exists(projection: GraphProjection, cleanup_id: str) -> bool:
    return cleanup_applied_ids_view(projection).get(cleanup_id) is True


def _cleanup_secret_paths(payload: dict[str, Any]) -> set[str]:
    paths = payload.get("paths")
    if not isinstance(paths, list):
        return set()
    return {path for path in cast(list[Any], paths) if isinstance(path, str) and path}


def _record_contains_any_path(record_payload: dict[str, Any], paths: set[str]) -> str | None:
    if not paths:
        return None
    for key in (
        "paths",
        "tracked",
        "untracked",
        "ignored",
        "external",
        "classifications",
        "residue",
        "rejected_paths",
    ):
        entries = record_payload.get(key)
        if not isinstance(entries, list):
            continue
        for raw_entry in cast(list[Any], entries):
            if not isinstance(raw_entry, dict):
                continue
            entry = cast(dict[str, Any], raw_entry)
            path = entry.get("path")
            if isinstance(path, str) and path in paths:
                return path
    return None


def apply_record_cleanup_applied(
    projection: GraphProjection,
    events: list[EventEnvelope],
    payload: RecordCleanupAppliedCommand,
    make_event: Callable[[str, dict[str, Any]], EventEnvelope],
) -> list[EventEnvelope]:
    del events
    cleanup_id = payload.cleanup_id
    requested = _cleanup_requested_event(projection, cleanup_id)
    if requested is None:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                f"unknown cleanup_requested: {cleanup_id}",
            )
        ]
    requested_payload = requested.model_dump(mode="json")
    if _cleanup_applied_exists(projection, cleanup_id):
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                f"cleanup already applied: {cleanup_id}",
            )
        ]
    record_id = requested_payload.get("file_state_record_id")
    records = file_state_records_view(projection)
    if not isinstance(record_id, str) or record_id not in records:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                f"unknown cleanup file_state record: {record_id}",
            )
        ]
    existing_superseding = next(
        (
            record
            for record in records.values()
            if record.record_id != record_id
            and record.supersedes_record_id == record_id
            and record.cleanup_id == cleanup_id
        ),
        None,
    )
    if existing_superseding is not None:
        applied_payload = CleanupAppliedPayload.model_validate(
            {
                "cleanup_id": cleanup_id,
                "file_state_record_id": record_id,
                "superseding_record_id": existing_superseding.record_id,
                "old_snapshot_id": requested_payload.get("snapshot_id"),
                "new_snapshot_id": existing_superseding.snapshot_id,
                "paths": requested_payload.get("paths", []),
                "authority": requested_payload.get("authority") or "gatekeeper",
                "reason": payload.reason or requested_payload.get("reason"),
                "execution_id": requested_payload.get("execution_id"),
                "deleted_snapshot_ref": payload.deleted_snapshot_ref,
            }
        ).model_dump(mode="json")
        return [make_event("cleanup_applied", applied_payload)]
    compromised_record = records[record_id]
    compromised_snapshot_id = compromised_record.snapshot_id
    if requested_payload.get("snapshot_id") != compromised_snapshot_id:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                "cleanup snapshot_id does not match compromised record",
            )
        ]
    command_record = payload.superseding_file_state_record
    if command_record.supersedes_record_id not in {None, record_id}:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                "superseding record does not match cleanup target",
            )
        ]
    if command_record.cleanup_id not in {None, cleanup_id}:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                "superseding record cleanup_id does not match cleanup target",
            )
        ]
    record = command_record.model_copy(
        update={"supersedes_record_id": record_id, "cleanup_id": cleanup_id}
    )
    if record.snapshot_id == compromised_snapshot_id:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                "superseding record must use a different snapshot_id",
            )
        ]
    retained_secret_path = _record_contains_any_path(
        record.model_dump(mode="json"), _cleanup_secret_paths(requested_payload)
    )
    if retained_secret_path is not None:
        return [
            command_rejected(
                make_event,
                "record_cleanup_applied",
                f"superseding record still contains cleanup secret path: {retained_secret_path}",
            )
        ]
    applied_payload = CleanupAppliedPayload.model_validate(
        {
            "cleanup_id": cleanup_id,
            "file_state_record_id": record_id,
            "superseding_record_id": record.record_id,
            "old_snapshot_id": requested.snapshot_id,
            "new_snapshot_id": record.snapshot_id,
            "paths": requested.paths,
            "authority": requested.authority or "gatekeeper",
            "reason": payload.reason or requested.reason,
            "execution_id": requested.execution_id,
            "deleted_snapshot_ref": payload.deleted_snapshot_ref,
        }
    ).model_dump(mode="json")
    accepted_payload = record.model_dump(mode="json")
    # The superseding record must exist before the cleanup that names it.
    return [
        make_event("output_record_accepted", accepted_payload),
        make_event("file_state_accepted", accepted_payload),
        make_event("cleanup_applied", applied_payload),
    ]


def handle_record_gatekeeper_verdicts(
    invocation: CommandInvocation,
    payload: RecordGatekeeperVerdictsCommand,
) -> list[EventEnvelope]:
    return apply_record_gatekeeper_verdicts(
        invocation.projection,
        payload,
        invocation.make_event,
    )


def handle_record_cleanup_applied(
    invocation: CommandInvocation,
    payload: RecordCleanupAppliedCommand,
) -> list[EventEnvelope]:
    return apply_record_cleanup_applied(
        invocation.projection,
        invocation.events,
        payload,
        invocation.make_event,
    )


__all__ = [
    "apply_callback_command",
    "claim_from_dict",
    "handle_acknowledge_start",
    "handle_raise_appeal",
    "handle_record_cleanup_applied",
    "handle_record_decision",
    "handle_record_gatekeeper_verdicts",
    "handle_record_node_usage",
    "handle_record_requirement_revision",
    "handle_record_support_evidence",
    "handle_submit_callback",
    "is_chain_planner",
    "resource_claim_payload",
    "session_carryover_record_id",
]
