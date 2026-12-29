"""Pure runner execution-boundary command handlers."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from typing import Any, cast

from pydantic import BaseModel, ConfigDict

from orchestrator.graph.command_types import EventFactory
from orchestrator.graph.commands.patches import apply_patch_command
from orchestrator.graph.commands.callbacks import apply_callback_command
from orchestrator.graph.command_models import (
    CheckpointTaskBuilderCommand,
    CommandInvocation,
    RecordExecutionBudgetExhaustionCommand,
    CompleteValidationEnvironmentBlockageResolutionCommand,
    CompleteRunnerRecoveryCommand,
    RecordDecisionAnswerRejectionCommand,
    FinalizeRunnerExecutionCommand,
    RecordRunnerBaselineCommand,
    RecordManagedSnapshotCleanupAppliedCommand,
    RequestRunnerRecoveryCommand,
    ResolveValidationEnvironmentBlockageCommand,
    StageRunnerSubmissionCommand,
    SubmitPatchCommand,
    WitnessRunnerCompletionCommand,
    PatchCommandContext,
)
from orchestrator.graph.decisions import (
    DecisionSubmissionEnvelope,
    compile_decision,
    compile_implementation_plan,
    decision_answer_schema_for_node,
    decode_submission_payload,
    resolve_decision_context,
    resolve_decision_applicability,
    decision_recovery_uses_legacy_contract,
)
from orchestrator.graph.models import EventEnvelope, FileStateRecord, LeaseRevokedPayload
from orchestrator.graph.models import Actor, ActorKind
from orchestrator.graph.projection_collections import thaw_json
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projections import reduce_event
from orchestrator.graph.recovery_policy import failure_record_payload
from orchestrator.graph.projection_queries import (
    attempt_supervision_deadline_expired,
    cleanup_applied_ids_view,
    cleanup_requested_events_view,
    execution_attempts_view,
    leases_view,
    node_attempts_view,
    node_max_attempts_view,
    node_payload_view,
    run_state,
    task_units_view,
)
from orchestrator.graph.retry_policy import effective_node_attempt_number
from orchestrator.graph.projection_queries import (
    cache_authority_binding,
    cache_authority_is_new_format,
    lease_by_id,
    node_cache_authority_hash,
    non_gap_planner_completion_contract_satisfied,
)
from orchestrator.graph.cache_authority import RunnerCacheRoot, validate_authorized_cache_roots
from orchestrator.graph.boundary_types import (
    MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT,
    derive_recovery_paths,
    recovery_proof_hash,
    require_recordable_recovery,
    validate_callback_json,
)
from orchestrator.graph.callbacks import callback_payload_identity
from orchestrator.graph.event_emission import command_rejected


class ExecutionAdmissionResult(BaseModel):
    """Typed result of the shared, side-effect-free execution permission check."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    outcome: Literal["allowed", "rejected"]
    reason: str | None = None


def execution_admission(
    projection: GraphProjection,
    *,
    actor: Actor,
    operation: Literal[
        "dispatch_baseline",
        "submit",
        "graph_patch",
        "grade",
        "clarification",
        "observation",
        "stop_observation",
        "recovery",
        "finalization",
        "human_repair",
    ],
    execution_id: str,
    node_id: str,
    lease_id: str,
    lease_generation: int,
    now: datetime,
    exact_receipt_retry: bool = False,
) -> ExecutionAdmissionResult:
    """Resolve attempt permission from current immutable state and injected time."""
    if actor.kind == ActorKind.HUMAN:
        return ExecutionAdmissionResult(
            outcome="allowed" if operation == "human_repair" else "rejected",
            reason=None
            if operation == "human_repair"
            else "human actor cannot use agent authority",
        )
    attempt = execution_attempts_view(projection).get(execution_id)
    if actor.kind != ActorKind.AGENT:
        if operation in {"recovery", "finalization"} and actor.kind != ActorKind.CONTROLLER:
            return ExecutionAdmissionResult(
                outcome="rejected", reason="operation requires controller authority"
            )
        if (
            attempt is None
            or attempt.node_id != node_id
            or attempt.lease_id != lease_id
            or attempt.lease_generation != lease_generation
        ):
            return ExecutionAdmissionResult(
                outcome="rejected", reason="execution identity mismatch"
            )
        if operation in {"observation", "stop_observation"}:
            return ExecutionAdmissionResult(outcome="allowed")
        if operation == "recovery":
            allowed = attempt.state in {
                "baseline_captured",
                "submission_staged",
                "completion_witnessed",
            }
            return ExecutionAdmissionResult(
                outcome="allowed" if allowed else "rejected",
                reason=None if allowed else "attempt does not permit recovery",
            )
        if operation == "finalization":
            allowed = attempt.state == "completion_witnessed"
            return ExecutionAdmissionResult(
                outcome="allowed" if allowed else "rejected",
                reason=None if allowed else "completion is not witnessed",
            )
        return ExecutionAdmissionResult(outcome="rejected", reason="actor lacks this operation")
    if actor.node_id != node_id:
        return ExecutionAdmissionResult(outcome="rejected", reason="actor does not match proposer")
    if (
        operation == "submit"
        and exact_receipt_retry
        and attempt is not None
        and attempt.node_id == node_id
        and attempt.lease_id == lease_id
        and attempt.lease_generation == lease_generation
        and attempt.state
        in {
            "submission_staged",
            "completion_witnessed",
            "recovery_requested",
            "recovered",
            "finalized",
        }
    ):
        return ExecutionAdmissionResult(outcome="allowed")
    if projection.lifecycle.run_state != "active":
        return ExecutionAdmissionResult(outcome="rejected", reason="graph run is not active")
    lease = lease_by_id(projection, lease_id)
    if (
        lease is None
        or lease.state != "active"
        or lease.execution_id != execution_id
        or lease.node_id != node_id
        or lease.generation != lease_generation
    ):
        return ExecutionAdmissionResult(outcome="rejected", reason="active lease identity mismatch")
    if operation == "dispatch_baseline":
        if attempt is not None:
            return ExecutionAdmissionResult(
                outcome="rejected", reason="execution already has an attempt"
            )
        return ExecutionAdmissionResult(outcome="allowed")
    if (
        attempt is None
        or attempt.node_id != node_id
        or attempt.lease_id != lease_id
        or attempt.lease_generation != lease_generation
    ):
        return ExecutionAdmissionResult(outcome="rejected", reason="execution identity mismatch")
    if operation in {"observation", "stop_observation"}:
        return ExecutionAdmissionResult(outcome="allowed")
    if operation in {"recovery", "finalization", "human_repair", "dispatch_baseline"}:
        return ExecutionAdmissionResult(outcome="rejected", reason="actor lacks this operation")
    if attempt.state == "baseline_captured":
        if attempt.execution_budget_exhausted_at is not None or (
            attempt.execution_deadline_at is not None and now >= attempt.execution_deadline_at
        ):
            return ExecutionAdmissionResult(
                outcome="rejected", reason="pre-submit execution budget exhausted"
            )
        return ExecutionAdmissionResult(outcome="allowed")
    reason = (
        "submission is already staged; execution does not permit further mutation"
        if attempt.state
        in {
            "submission_staged",
            "completion_witnessed",
            "recovery_requested",
            "recovered",
            "finalized",
        }
        else "attempt state does not permit mutation"
    )
    return ExecutionAdmissionResult(outcome="rejected", reason=reason)


def _decision_staleness_reason(
    events: list[EventEnvelope],
    *,
    base_graph_position: int,
    read_set: tuple[str, ...],
) -> str | None:
    """Reject only post-answer events that touch frozen decision authority."""
    authority = set(read_set)
    for event in events:
        if event.position <= base_graph_position:
            continue
        payload = event.payload
        if event.event_type == "run_lifecycle_changed":
            if payload.get("to_state") in {"cancelling", "cancelled", "failed"}:
                return f"decision run authority changed at {event.event_id}"
            continue
        if event.event_type == "node_state_changed":
            if payload.get("node_id") in authority and payload.get("new_state") in {
                "retired",
                "cancelled",
            }:
                return f"decision node authority changed at {event.event_id}"
            continue
        if event.event_type not in {
            "requirement_revision_recorded",
            "node_authority_changed",
            "plan_region_marked_suspect",
        }:
            continue
        touched: set[str] = set()
        for key in (
            "node_id",
            "record_id",
            "requirement_id",
            "version_id",
            "requirement_version_id",
        ):
            value = payload.get(key)
            if isinstance(value, str):
                touched.add(value)
        raw_region = payload.get("region_node_ids")
        if isinstance(raw_region, list):
            touched.update(item for item in cast(list[Any], raw_region) if isinstance(item, str))
        if touched & authority:
            return f"decision read authority changed at {event.event_id}"
    return None


def _conflict(make_event: Any, command: str, reason: str) -> list[EventEnvelope]:
    return [make_event("command_rejected", {"command_type": command, "reason": reason})]


def _work_result_failure_reason(answer: object) -> str | None:
    """Extract the typed blocker reason for the authoritative failed transition."""
    if not isinstance(answer, dict):
        return None
    typed_answer = cast(dict[str, object], answer)
    if typed_answer.get("status") != "blocked":
        return None
    blocker = typed_answer.get("blocker")
    if not isinstance(blocker, dict):
        return None
    reason = cast(dict[str, object], blocker).get("reason")
    return reason if isinstance(reason, str) else None


def _same_identity(attempt: Any, payload: Any) -> bool:
    return (
        attempt.node_id == payload.node_id
        and attempt.lease_id == payload.lease_id
        and attempt.lease_generation == payload.lease_generation
    )


def _authority_reason(projection: GraphProjection, payload: Any) -> str | None:
    """Bind every boundary fact to its snapshot, node, and active lease."""
    binding = cache_authority_binding(projection)
    supplied = getattr(payload, "cache_authority_hash", None)
    expected = binding.hash
    node_hash = node_cache_authority_hash(projection, payload.node_id)
    lease = lease_by_id(projection, payload.lease_id)
    if cache_authority_is_new_format(projection) and supplied != expected:
        return "cache_authority_hash does not match routine snapshot"
    if supplied is not None and supplied != expected:
        return "cache_authority_hash does not match routine snapshot"
    if cache_authority_is_new_format(projection) and node_hash != expected:
        return "node cache_authority_hash does not match routine snapshot"
    if lease is None or lease.cache_authority_hash not in (
        {expected} if cache_authority_is_new_format(projection) else {None, expected}
    ):
        return "lease cache_authority_hash does not match routine snapshot"
    roots = getattr(payload, "observed_cache_roots", getattr(payload, "cache_roots", ()))
    evidence = getattr(payload, "cache_status_evidence", ())
    try:
        validate_authorized_cache_roots(roots, binding.policy, status=evidence)
    except ValueError as exc:
        return str(exc)
    return None


def _authorized_roots(attempt: Any, roots: Any) -> list[RunnerCacheRoot]:
    from orchestrator.graph.cache_authority import latest_cache_root_union

    return list(
        latest_cache_root_union(
            *(
                tuple(value for value in phase if not isinstance(value, str))
                for phase in (
                    attempt.baseline_cache_roots,
                    attempt.staged_cache_roots,
                    attempt.final_cache_roots,
                    attempt.recovery_observed_cache_roots,
                    roots,
                )
            )
        )
    )


def handle_record_runner_baseline(
    invocation: CommandInvocation,
    payload: RecordRunnerBaselineCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, clock, id_gen
    if context.lifecycle_stop_pending:
        return _conflict(
            make_event,
            "record_runner_baseline",
            "run pause or cancel is pending",
        )
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, "record_runner_baseline", reason)
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    # Resolve once, after validation and before comparing a duplicate receipt.
    # A start allowance or a renewable lease is not a wall-clock limit.
    seconds = payload.execution_budget_seconds
    limit = context.max_execution_wall_seconds
    if limit is not None:
        seconds = limit if seconds is None else min(seconds, limit)
    elif (
        attempt is not None
        and attempt.execution_budget_seconds == 7200
        and "execution_budget_seconds" not in payload.model_fields_set
    ):
        # Historical dispatch omitted the field even though the old command
        # recorded two hours. Only a retry may inherit that recorded value.
        seconds = attempt.execution_budget_seconds
    event_payload = payload.model_dump(mode="json", exclude={"cache_roots"})
    event_payload["execution_budget_seconds"] = seconds
    if attempt is not None:
        if (
            attempt.state == "baseline_captured"
            and attempt.node_id == payload.node_id
            and attempt.lease_id == payload.lease_id
            and attempt.lease_generation == payload.lease_generation
            and attempt.lease_base_snapshot_id == payload.lease_base_snapshot_id
            and attempt.baseline_snapshot_id == payload.baseline_snapshot_id
            and attempt.baseline_snapshot_ref == payload.baseline_snapshot_ref
            and attempt.baseline_commit_sha == payload.baseline_commit_sha
            and attempt.baseline_tree_sha == payload.baseline_tree_sha
            and attempt.baseline_boundary_hash == payload.boundary_hash
            and attempt.execution_budget_seconds == seconds
            and tuple(item.model_dump(mode="json") for item in attempt.baseline_entries)
            == tuple(event_payload["entries"])
            and tuple(attempt.baseline_cache_roots) == tuple(payload.cache_roots)
        ):
            return []
        return _conflict(make_event, "record_runner_baseline", "execution baseline conflicts")
    admission = execution_admission(
        projection,
        actor=Actor(kind=ActorKind.AGENT, node_id=payload.node_id),
        operation="dispatch_baseline",
        execution_id=payload.execution_id,
        node_id=payload.node_id,
        lease_id=payload.lease_id,
        lease_generation=payload.lease_generation,
        now=invocation.clock.now(),
    )
    if admission.outcome == "rejected":
        return _conflict(
            make_event, "record_runner_baseline", admission.reason or "execution denied"
        )
    lease = lease_by_id(projection, payload.lease_id)
    if (
        lease is None
        or lease.state != "active"
        or lease.execution_id != payload.execution_id
        or lease.node_id != payload.node_id
        or lease.generation != payload.lease_generation
        or lease.base_snapshot_id
        != (payload.lease_base_snapshot_id or payload.baseline_snapshot_id)
    ):
        return _conflict(
            make_event, "record_runner_baseline", "unknown or incompatible active lease"
        )
    return [make_event("runner_baseline_recorded", event_payload)]


def handle_record_execution_budget_exhaustion(
    invocation: CommandInvocation,
    payload: RecordExecutionBudgetExhaustionCommand,
) -> list[EventEnvelope]:
    """Persist controller-observed expiry of a canonical pre-submit deadline."""
    make_event = invocation.make_event
    actor = invocation.context.actor
    if actor is not None and actor.kind != ActorKind.CONTROLLER:
        return _conflict(
            make_event,
            "record_execution_budget_exhaustion",
            "only the controller may record execution budget expiry",
        )
    attempt = execution_attempts_view(invocation.projection).get(payload.execution_id)
    if (
        attempt is None
        or attempt.state != "baseline_captured"
        or attempt.node_id != payload.node_id
        or attempt.lease_id != payload.lease_id
        or attempt.lease_generation != payload.lease_generation
        or attempt.execution_deadline_at != payload.deadline_at
    ):
        return _conflict(
            make_event,
            "record_execution_budget_exhaustion",
            "execution budget identity or deadline conflicts with the attempt",
        )
    if attempt.execution_budget_exhausted_at is not None:
        return []
    if not attempt_supervision_deadline_expired(attempt, invocation.clock.now()):
        return _conflict(
            make_event,
            "record_execution_budget_exhaustion",
            "execution budget deadline has not elapsed",
        )
    lease = lease_by_id(invocation.projection, payload.lease_id)
    if (
        lease is None
        or lease.state != "active"
        or lease.execution_id != payload.execution_id
        or lease.node_id != payload.node_id
        or lease.generation != payload.lease_generation
    ):
        return _conflict(
            make_event,
            "record_execution_budget_exhaustion",
            "execution budget lease is no longer active",
        )
    return [
        make_event(
            "runner_execution_budget_exhausted",
            payload.model_dump(mode="json"),
        )
    ]


def handle_record_decision_answer_rejection(
    invocation: CommandInvocation,
    payload: RecordDecisionAnswerRejectionCommand,
) -> list[EventEnvelope]:
    """Persist one received invalid answer without consuming execution budget."""

    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, context, id_gen
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(
            make_event,
            "record_decision_answer_rejection",
            "unknown or incompatible execution baseline",
        )
    existing = next(
        (
            item
            for item in attempt.decision_answer_rejections
            if item.delivery_id == payload.delivery_id
        ),
        None,
    )
    event_payload = payload.as_event_payload().model_dump(mode="python")
    if existing is not None:
        existing_payload = {
            **existing.model_dump(mode="python"),
            "position": None,
        }
        expected_payload = {
            **event_payload,
            "position": None,
        }
        if existing_payload == expected_payload:
            return []
        return _conflict(
            make_event,
            "record_decision_answer_rejection",
            "decision answer delivery identity conflicts",
        )
    admission = execution_admission(
        projection,
        actor=Actor(kind=ActorKind.AGENT, node_id=payload.node_id),
        operation="submit",
        execution_id=payload.execution_id,
        node_id=payload.node_id,
        lease_id=payload.lease_id,
        lease_generation=payload.lease_generation,
        now=clock.now(),
    )
    if admission.outcome != "allowed":
        return _conflict(
            make_event,
            "record_decision_answer_rejection",
            admission.reason or "execution lacks submission authority",
        )
    if attempt.state != "baseline_captured":
        return _conflict(
            make_event,
            "record_decision_answer_rejection",
            "decision answer rejection arrived after staging",
        )
    if len(attempt.decision_answer_rejections) >= MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT:
        return _conflict(
            make_event,
            "record_decision_answer_rejection",
            "submission rejection allowance exhausted",
        )
    return [make_event("decision_answer_rejected", event_payload)]


def handle_stage_runner_submission(
    invocation: CommandInvocation,
    payload: StageRunnerSubmissionCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del command_type, clock, id_gen
    if (
        payload.validation_witness is not None
        and payload.validation_witness.get("run_id") != context.run_id
    ):
        return _conflict(
            make_event,
            "stage_runner_submission",
            "validation_witness run_id does not match graph run",
        )
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(
            make_event, "stage_runner_submission", "unknown or incompatible execution baseline"
        )
    _, payload_size_bytes = validate_callback_json(payload.payload)
    digest, canonical_size_bytes = callback_payload_identity(payload.payload)
    if payload_size_bytes != canonical_size_bytes:
        return _conflict(make_event, "stage_runner_submission", "payload size is not canonical")
    if payload.payload_hash is not None and payload.payload_hash != digest:
        return _conflict(
            make_event, "stage_runner_submission", "payload_hash does not match payload"
        )
    if payload.payload_ref is not None and (
        payload.payload_ref.content_hash != digest
        or payload.payload_ref.artifact_id != digest
        or payload.payload_ref.size_bytes != payload_size_bytes
    ):
        return _conflict(
            make_event, "stage_runner_submission", "payload_ref does not match payload"
        )
    if attempt.state != "baseline_captured":
        same = (
            attempt.state
            in {
                "submission_staged",
                "completion_witnessed",
                "recovery_requested",
                "recovered",
                "finalized",
            }
            and attempt.idempotency_key == payload.idempotency_key
            and attempt.payload_hash == digest
            and attempt.staged_boundary_hash == payload.boundary_hash
            and tuple(attempt.staged_boundary_entries) == tuple(payload.boundary_entries)
            and attempt.staged_snapshot_id == payload.staged_snapshot_id
            and attempt.staged_snapshot_ref == payload.staged_snapshot_ref
            and attempt.staged_commit_sha == payload.staged_commit_sha
            and attempt.staged_tree_sha == payload.staged_tree_sha
            and attempt.observed_graph_position == payload.observed_graph_position
            and attempt.is_mutating == payload.is_mutating
            and attempt.complete_node == payload.complete_node
            and attempt.new_state == payload.new_state
            and attempt.payload_size_bytes == payload_size_bytes
            and attempt.staged_cache_roots == tuple(payload.cache_roots)
            and attempt.staged_cache_status_evidence == tuple(payload.cache_status_evidence)
            and attempt.cache_authority_hash == payload.cache_authority_hash
            and thaw_json(attempt.validation_witness) == payload.validation_witness
        )
        if same:
            admission = execution_admission(
                projection,
                actor=Actor(kind=ActorKind.AGENT, node_id=payload.node_id),
                operation="submit",
                execution_id=payload.execution_id,
                node_id=payload.node_id,
                lease_id=payload.lease_id,
                lease_generation=payload.lease_generation,
                now=invocation.clock.now(),
                exact_receipt_retry=True,
            )
            if admission.outcome == "allowed":
                return []
            return _conflict(
                make_event, "stage_runner_submission", admission.reason or "receipt lookup denied"
            )
        return _conflict(make_event, "stage_runner_submission", "execution submission conflicts")
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, "stage_runner_submission", reason)
    admission = execution_admission(
        projection,
        actor=Actor(kind=ActorKind.AGENT, node_id=payload.node_id),
        operation="submit",
        execution_id=payload.execution_id,
        node_id=payload.node_id,
        lease_id=payload.lease_id,
        lease_generation=payload.lease_generation,
        now=invocation.clock.now(),
    )
    if admission.outcome == "rejected":
        if admission.reason == "pre-submit execution budget exhausted":
            if attempt.execution_budget_exhausted_at is not None:
                return _conflict(
                    make_event,
                    "stage_runner_submission",
                    "pre-submit execution budget exhausted",
                )
            budget_event = make_event(
                "runner_execution_budget_exhausted",
                {
                    "execution_id": payload.execution_id,
                    "node_id": payload.node_id,
                    "lease_id": payload.lease_id,
                    "lease_generation": payload.lease_generation,
                    "deadline_at": attempt.execution_deadline_at,
                },
            )
            return [
                budget_event,
                make_event(
                    "command_rejected",
                    {
                        "command_type": "stage_runner_submission",
                        "reason": "pre-submit execution budget exhausted",
                    },
                ),
            ]
        return _conflict(
            make_event, "stage_runner_submission", admission.reason or "execution denied"
        )
    if len(attempt.decision_answer_rejections) >= MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT:
        return _conflict(
            make_event,
            "stage_runner_submission",
            "submission rejection allowance exhausted",
        )
    decision_envelope = None
    try:
        applicability = resolve_decision_applicability(projection, payload.node_id)
        interaction_contract = "decision-v1" if applicability is not None else "legacy"
        decoded = decode_submission_payload(
            cast(dict[str, Any], payload.payload),
            interaction_contract=interaction_contract,
        )
    except (TypeError, ValueError) as exc:
        return _conflict(
            make_event,
            "stage_runner_submission",
            f"submission payload does not match frozen authority: {exc}",
        )
    if isinstance(decoded, DecisionSubmissionEnvelope):
        decision_envelope = decoded
        try:
            if applicability is None or applicability.family not in {
                "discovery_brief",
                "implementation_plan",
                "batch_decision",
                "correction_decision",
                "verification_decision",
                "work_result",
            }:
                raise ValueError("decision family is not activated")
            resolved = resolve_decision_context(projection, payload.node_id)
            schema_id, schema_version, schema_sha256, _schema = decision_answer_schema_for_node(
                projection, payload.node_id
            )
            request = decision_envelope.request
            if (
                request.execution_id != payload.execution_id
                or request.routine_snapshot_record_id != applicability.routine_snapshot_record_id
                or request.answer_schema_id != schema_id
                or request.answer_schema_version != schema_version
                or request.answer_schema_sha256 != schema_sha256
                or request.bound_inputs != resolved.bound_inputs
                or (
                    set(decision_envelope.answer) != {applicability.output_port}
                    and applicability.family != "work_result"
                )
            ):
                authority = (
                    "exact successor authority"
                    if applicability.family == "batch_decision"
                    else "exact initial-planning authority"
                )
                raise ValueError(f"decision request does not match {authority}")
            thawed_answer = cast(dict[str, Any], thaw_json(decision_envelope.answer))
            if applicability.family == "work_result":
                if payload.controller_output_records is None:
                    raise ValueError("worker result is missing controller-owned output records")
                compilation = compile_decision(
                    projection,
                    node_id=payload.node_id,
                    decision_request_id=request.decision_request_id,
                    base_graph_position=payload.observed_graph_position,
                    answer=cast(dict[str, Any], thawed_answer.get("decision")),
                )
                if stale := _decision_staleness_reason(
                    events,
                    base_graph_position=payload.observed_graph_position,
                    read_set=compilation.read_set,
                ):
                    raise ValueError(stale)
                raw_outputs = thawed_answer
                node_outputs = (node_payload_view(projection, payload.node_id) or {}).get("outputs")
                declared_semantic_ports: set[str] = set()
                if isinstance(node_outputs, list):
                    for raw_output in cast(list[Any], node_outputs):
                        if not isinstance(raw_output, dict):
                            continue
                        output = cast(dict[str, Any], raw_output)
                        port = output.get("port")
                        if output.get("schema") == "SemanticArtifact" and isinstance(port, str):
                            declared_semantic_ports.add(port)
                allowed_answer_ports = {"decision", *declared_semantic_ports}
                if set(raw_outputs) - allowed_answer_ports:
                    raise ValueError("worker result answer contains an undeclared output")
                missing_semantic_ports: set[str] = set()
                if isinstance(node_outputs, list):
                    for raw_output in cast(list[Any], node_outputs):
                        if not isinstance(raw_output, dict):
                            continue
                        output = cast(dict[str, Any], raw_output)
                        port = output.get("port")
                        if (
                            output.get("schema") == "SemanticArtifact"
                            and output.get("required") is not False
                            and isinstance(port, str)
                            and port not in raw_outputs
                        ):
                            missing_semantic_ports.add(port)
                if missing_semantic_ports:
                    raise ValueError(
                        "worker result answer is missing required semantic outputs "
                        f"{sorted(missing_semantic_ports)}"
                    )
                validation_payload = payload.model_copy(
                    update={"payload": {"output_records": payload.controller_output_records}}
                )
                validation = apply_callback_command(
                    projection,
                    events,
                    validation_payload,
                    context.run_id,
                    make_event,
                    allow_recorded_runner_execution=True,
                )
                if not validation or validation[0].event_type != "callback_accepted":
                    detail = (
                        f"{validation[0].event_type}: {validation[0].payload}"
                        if validation
                        else "empty callback plan"
                    )
                    raise ValueError(f"worker result callback is not admissible: {detail}")
                owns_file_state_snapshot = _accepted_file_state_owns_staged_snapshot(
                    validation, payload
                )
            elif applicability.family == "implementation_plan":
                plan_compilation = compile_implementation_plan(
                    projection,
                    node_id=payload.node_id,
                    execution_id=payload.execution_id,
                    answer=cast(dict[str, Any], thawed_answer["semantic_artifact"]),
                )
                if stale := _decision_staleness_reason(
                    events,
                    base_graph_position=payload.observed_graph_position,
                    read_set=plan_compilation.read_set,
                ):
                    raise ValueError(stale)
                patch_plan = apply_patch_command(
                    projection,
                    events,
                    SubmitPatchCommand(
                        patch_id=plan_compilation.patch_id,
                        base_graph_position=payload.observed_graph_position,
                        ops=list(plan_compilation.ops),
                    ),
                    PatchCommandContext(
                        run_id=context.run_id,
                        current_graph_position=context.current_graph_position,
                        proposed_by_node_id=payload.node_id,
                        actor_role="controller",
                    ),
                    make_event,
                )
                if not patch_plan or patch_plan[0].event_type != "graph_patch_accepted":
                    raise ValueError("implementation plan successor patch is not admissible")
                prospective = projection
                for offset, item in enumerate(patch_plan, start=1):
                    prospective = reduce_event(
                        prospective,
                        item.model_copy(
                            update={"position": context.current_graph_position + offset}
                        ),
                        enforce_relationships=True,
                    )
                validation_payload = payload.model_copy(
                    update={
                        "observed_graph_position": (
                            context.current_graph_position + len(patch_plan)
                        ),
                        "payload": {
                            "output_records": [
                                plan_compilation.semantic_record.model_dump(
                                    mode="json", by_alias=True
                                )
                            ]
                        },
                    }
                )
                validation = apply_callback_command(
                    prospective,
                    [],
                    validation_payload,
                    context.run_id,
                    make_event,
                    allow_recorded_runner_execution=True,
                )
                if not validation or validation[0].event_type != "callback_accepted":
                    detail = (
                        f"{validation[0].event_type}: {validation[0].payload}"
                        if validation
                        else "empty callback plan"
                    )
                    raise ValueError(f"implementation plan callback is not admissible: {detail}")
                owns_file_state_snapshot = False
            else:
                compilation = compile_decision(
                    projection,
                    node_id=payload.node_id,
                    decision_request_id=request.decision_request_id,
                    base_graph_position=payload.observed_graph_position,
                    answer=cast(dict[str, Any], thawed_answer["decision"]),
                )
                if stale := _decision_staleness_reason(
                    events,
                    base_graph_position=payload.observed_graph_position,
                    read_set=compilation.read_set,
                ):
                    raise ValueError(stale)
                patch_plan = []
                if applicability.family != "verification_decision":
                    patch_plan = apply_patch_command(
                        projection,
                        events,
                        SubmitPatchCommand(
                            patch_id=compilation.patch_id,
                            base_graph_position=compilation.base_graph_position,
                            ops=list(compilation.ops),
                        ),
                        PatchCommandContext(
                            run_id=context.run_id,
                            current_graph_position=context.current_graph_position,
                            actor=Actor(
                                kind=ActorKind.CONTROLLER,
                                id="decision-compiler",
                                role="decision-compiler",
                            ),
                            proposed_by_node_id=payload.node_id,
                            actor_role="planner",
                        ),
                        make_event,
                    )
                    if not patch_plan or patch_plan[0].event_type != "graph_patch_accepted":
                        raise ValueError("decision consequence patch is not admissible")
                validation = []
                if applicability.family == "verification_decision":
                    validation_payload = payload.model_copy(
                        update={
                            "payload": {
                                "output_records": [
                                    record.model_dump(mode="json", by_alias=True)
                                    for record in compilation.output_records
                                ]
                            }
                        }
                    )
                    validation = apply_callback_command(
                        projection,
                        [],
                        validation_payload,
                        context.run_id,
                        make_event,
                        allow_recorded_runner_execution=True,
                    )
                    if not validation or validation[0].event_type != "callback_accepted":
                        detail = (
                            f"{validation[0].event_type}: {validation[0].payload}"
                            if validation
                            else "empty callback plan"
                        )
                        raise ValueError(
                            f"verification decision callback is not admissible: {detail}"
                        )
                owns_file_state_snapshot = False
        except (TypeError, ValueError) as exc:
            return _conflict(
                make_event,
                "stage_runner_submission",
                f"decision submission invalid: {exc}",
            )
        validation = validation if applicability.family == "implementation_plan" else []
    else:
        # Reuse the established callback validator/contract checks, but deliberately
        # discard its effect events until the boundary is finalized.
        validation = apply_callback_command(
            projection,
            events,
            payload,
            context.run_id,
            make_event,
            allow_recorded_runner_execution=True,
        )
        if not validation or validation[0].event_type != "callback_accepted":
            return [make_event(item.event_type, item.payload) for item in validation]
        if any(item.event_type == "file_state_rejected" for item in validation):
            # A rejected boundary has no accepted snapshot. Preserve the callback
            # and rejection facts so runtime recovery is armed.
            return [make_event(item.event_type, item.payload) for item in validation]
        owns_file_state_snapshot = _accepted_file_state_owns_staged_snapshot(validation, payload)
    staged = {
        "execution_id": payload.execution_id,
        "node_id": payload.node_id,
        "lease_id": payload.lease_id,
        "lease_generation": payload.lease_generation,
        "idempotency_key": payload.idempotency_key,
        # Inline bodies are retained only for legacy command callers. Runtime
        # staging always supplies a CAS ref and therefore emits no body.
        **(
            {"payload_ref": payload.payload_ref.model_dump(mode="json")}
            if payload.payload_ref is not None
            else {"payload": payload.payload}
        ),
        **(
            {
                "decision_answer_receipt_ref": payload.decision_answer_receipt_ref.model_dump(
                    mode="json"
                )
            }
            if payload.decision_answer_receipt_ref is not None
            else {}
        ),
        "payload_hash": digest,
        "payload_size_bytes": payload_size_bytes,
        "close_request_id": f"close:{payload.execution_id}:{payload.idempotency_key}",
        "close_timeout_seconds": 180,
        "staged_snapshot_id": payload.staged_snapshot_id,
        "staged_snapshot_ref": payload.staged_snapshot_ref,
        "staged_commit_sha": payload.staged_commit_sha,
        "staged_tree_sha": payload.staged_tree_sha,
        "boundary_hash": payload.boundary_hash,
        "boundary_entries": [entry.model_dump(mode="json") for entry in payload.boundary_entries],
        "base_snapshot_id": payload.base_snapshot_id,
        "observed_graph_position": payload.observed_graph_position,
        "is_mutating": payload.is_mutating,
        "complete_node": payload.complete_node,
        "new_state": payload.new_state,
        "owns_file_state_snapshot": owns_file_state_snapshot,
        "cache_authority_hash": payload.cache_authority_hash,
        "cache_status_evidence": payload.cache_status_evidence,
        "validation_witness": payload.validation_witness,
        "disposition": "durably_staged",
    }
    return [
        make_event("runner_submission_staged", staged),
        make_event(
            "runner_close_requested",
            {
                "execution_id": payload.execution_id,
                "node_id": payload.node_id,
                "lease_id": payload.lease_id,
                "lease_generation": payload.lease_generation,
                "close_request_id": staged["close_request_id"],
                "close_timeout_seconds": staged["close_timeout_seconds"],
            },
        ),
    ]


def handle_checkpoint_task_builder(
    invocation: CommandInvocation,
    payload: CheckpointTaskBuilderCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    make_event = invocation.make_event
    command = invocation.command_type
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, command, reason)
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(make_event, command, "unknown or incompatible execution baseline")
    worker = node_payload_view(projection, payload.node_id) or {}
    unit_id = worker.get("task_region_id")
    facts = task_units_view(projection).get(unit_id) if isinstance(unit_id, str) else None
    if attempt.completion_disposition == "builder_checkpointed":
        if (
            attempt.final_snapshot_id == payload.final_snapshot_id
            and attempt.final_snapshot_ref == payload.final_snapshot_ref
            and attempt.final_commit_sha == payload.final_commit_sha
            and attempt.final_tree_sha == payload.final_tree_sha
            and attempt.final_boundary_hash == payload.boundary_hash
            and facts is not None
            and any(
                saved.execution_id == payload.execution_id
                and saved.reason == payload.reason
                and saved.report == payload.report
                for saved in facts.unit.builder_checkpoints
            )
        ):
            return []
        return _conflict(make_event, command, "builder checkpoint conflicts")

    lease = lease_by_id(projection, payload.lease_id)
    state = run_state(projection)
    if (
        state not in {"active", "pausing"}
        or lease is None
        or lease.state != "active"
        or attempt.state not in {"baseline_captured", "submission_staged", "completion_witnessed"}
        or facts is None
        or facts.unit.status != "open"
        or facts.unit.worker_node_id != payload.node_id
        or (payload.reason == "clean_exit" and attempt.state != "baseline_captured")
    ):
        return _conflict(make_event, command, "checkpoint requires an active task builder")

    baseline = {
        entry.path: (entry.file_type, entry.fingerprint) for entry in attempt.baseline_entries
    }
    current = {
        entry.path: (entry.file_type, entry.fingerprint) for entry in payload.boundary_entries
    }
    changed_paths = [
        path
        for path in sorted(baseline.keys() | current.keys())
        if baseline.get(path) != current.get(path)
    ]
    paused = payload.reason not in {"clean_exit", "local_repair"} or not changed_paths
    if payload.reason == "clean_exit" and not changed_paths and state == "active":
        continued_path_counts = {
            saved.changed_path_count
            for saved in facts.unit.builder_checkpoints
            if saved.revision == facts.unit.revision and not saved.paused
        }
        # Saved progress permits one unchanged continuation in this review revision.
        paused = not continued_path_counts or 0 in continued_path_counts
    return [
        make_event(
            "task_builder_checkpointed",
            {
                "unit_id": facts.unit_id,
                "revision": facts.unit.revision,
                "node_id": payload.node_id,
                "execution_id": payload.execution_id,
                "lease_id": payload.lease_id,
                "lease_generation": payload.lease_generation,
                "snapshot_id": payload.final_snapshot_id,
                "snapshot_ref": payload.final_snapshot_ref,
                "commit_sha": payload.final_commit_sha,
                "tree_sha": payload.final_tree_sha,
                "boundary_hash": payload.boundary_hash,
                "reason": payload.reason,
                "report": payload.report,
                "changed_path_count": len(changed_paths),
                "changed_paths": [path[:300] for path in changed_paths[:12]],
                "paused": paused,
            },
        ),
        make_event(
            "lease_revoked",
            {
                "lease_id": payload.lease_id,
                "node_id": payload.node_id,
                "generation": payload.lease_generation,
                "execution_id": payload.execution_id,
                "trigger": "task_builder_checkpointed",
            },
        ),
        make_event(
            "node_authority_changed",
            {
                "node_id": payload.node_id,
                **facts.worker_authority_payload,
                "base_snapshot_selection": "explicit_snapshot",
                "base_snapshot_candidate_id": payload.final_snapshot_id,
            },
        ),
        make_event(
            "node_state_changed",
            {
                "node_id": payload.node_id,
                "new_state": "suspended" if paused else "planned",
                "trigger": "task_builder_checkpointed",
            },
        ),
        *_snapshot_cleanup_events(make_event, attempt),
    ]


def handle_finalize_runner_execution(
    invocation: CommandInvocation,
    payload: FinalizeRunnerExecutionCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del command_type, clock, id_gen
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, "finalize_runner_execution", reason)
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(
            make_event, "finalize_runner_execution", "unknown or incompatible execution baseline"
        )
    if attempt.state == "finalized":
        same = (
            attempt.final_snapshot_id == payload.final_snapshot_id
            and attempt.final_snapshot_ref == payload.final_snapshot_ref
            and attempt.final_commit_sha == payload.final_commit_sha
            and attempt.final_tree_sha == payload.final_tree_sha
            and attempt.final_boundary_hash == payload.boundary_hash
            and tuple(attempt.final_boundary_entries) == tuple(payload.boundary_entries)
            and attempt.final_cache_roots == tuple(payload.cache_roots)
            and attempt.final_cache_status_evidence == tuple(payload.cache_status_evidence)
            and attempt.cache_authority_hash == payload.cache_authority_hash
        )
        return (
            []
            if same
            else _conflict(
                make_event, "finalize_runner_execution", "execution finalization conflicts"
            )
        )
    if attempt.state != "completion_witnessed":
        return _conflict(
            make_event,
            "finalize_runner_execution",
            "runner completion and final boundary are not durably witnessed",
        )
    if not _final_boundary_matches_attempt(attempt, payload):
        return _conflict(
            make_event,
            "finalize_runner_execution",
            "finalization does not match durable completion witness",
        )
    resolved_callback_payload = (
        payload.callback_payload
        if payload.callback_payload is not None
        else thaw_json(attempt.payload)
    )
    if not isinstance(resolved_callback_payload, dict):
        return _conflict(
            make_event,
            "finalize_runner_execution",
            "staged callback artifact was not resolved",
        )
    resolved_callback_payload = cast(dict[str, Any], resolved_callback_payload)
    _, resolved_size = validate_callback_json(resolved_callback_payload)
    resolved_hash, canonical_size = callback_payload_identity(resolved_callback_payload)
    if (
        resolved_size != canonical_size
        or resolved_hash != attempt.payload_hash
        or resolved_size != attempt.payload_size_bytes
    ):
        return _conflict(
            make_event,
            "finalize_runner_execution",
            "resolved callback payload does not match staged identity",
        )
    try:
        applicability = resolve_decision_applicability(projection, attempt.node_id)
        interaction_contract = "decision-v1" if applicability is not None else "legacy"
        decoded = decode_submission_payload(
            resolved_callback_payload,
            interaction_contract=interaction_contract,
        )
    except (TypeError, ValueError) as exc:
        return _conflict(
            make_event,
            "finalize_runner_execution",
            f"submission payload does not match frozen authority: {exc}",
        )
    decision_envelope = None
    if isinstance(decoded, DecisionSubmissionEnvelope):
        try:
            decision_envelope = decoded
            if attempt.runner_return_kind != "terminal_answer_completed":
                raise ValueError("decision finalization requires terminal_answer_completed")
            if applicability is None or applicability.family not in {
                "discovery_brief",
                "implementation_plan",
                "batch_decision",
                "correction_decision",
                "verification_decision",
                "work_result",
            }:
                raise ValueError("decision family is not activated")
            resolved = resolve_decision_context(projection, attempt.node_id)
            schema_id, schema_version, schema_sha256, _schema = decision_answer_schema_for_node(
                projection, attempt.node_id
            )
            request = decision_envelope.request
            if (
                request.execution_id != attempt.execution_id
                or request.bound_inputs != resolved.bound_inputs
                or request.routine_snapshot_record_id != resolved.routine_snapshot_record_id
                or request.answer_schema_id != schema_id
                or request.answer_schema_version != schema_version
                or request.answer_schema_sha256 != schema_sha256
            ):
                raise ValueError("staged decision bindings are stale")
            question_context = payload.decision_question_context
            if question_context is None:
                raise ValueError("protected decision question context was not resolved")
            context_hash, context_size = callback_payload_identity(question_context)
            if (
                context_hash != request.question_context_sha256
                or context_hash != request.question_context_ref.content_hash
                or context_hash != request.question_context_ref.artifact_id
                or context_size != request.question_context_ref.size_bytes
                or question_context != resolved.protected_question_context()
            ):
                raise ValueError("protected decision question context is stale or corrupt")
            thawed_answer = thaw_json(decision_envelope.answer)
            if not isinstance(thawed_answer, dict) or (
                applicability.family != "work_result"
                and set(thawed_answer) != {applicability.output_port}
            ):
                raise ValueError("staged decision answer is malformed")
            if applicability.family == "work_result":
                if payload.controller_output_records is None:
                    raise ValueError("worker result is missing controller-owned output records")
                compilation = compile_decision(
                    projection,
                    node_id=attempt.node_id,
                    decision_request_id=request.decision_request_id,
                    base_graph_position=cast(int, attempt.observed_graph_position),
                    answer=cast(dict[str, Any], thawed_answer.get("decision")),
                )
                if stale := _decision_staleness_reason(
                    events,
                    base_graph_position=cast(int, attempt.observed_graph_position),
                    read_set=compilation.read_set,
                ):
                    raise ValueError(stale)
                callback = {
                    "node_id": attempt.node_id,
                    "execution_id": attempt.execution_id,
                    "lease_id": attempt.lease_id,
                    "lease_generation": attempt.lease_generation,
                    "base_snapshot_id": (
                        attempt.callback_base_snapshot_id or attempt.baseline_snapshot_id
                    ),
                    "observed_graph_position": attempt.observed_graph_position,
                    "idempotency_key": attempt.idempotency_key,
                    "payload": {"output_records": payload.controller_output_records},
                    "is_mutating": attempt.is_mutating,
                    "complete_node": attempt.complete_node,
                    "new_state": attempt.new_state,
                }
                callback_plan = apply_callback_command(
                    projection,
                    events,
                    StageRunnerSubmissionCommand.model_validate(
                        {
                            **callback,
                            "staged_snapshot_id": attempt.staged_snapshot_id,
                            "staged_snapshot_ref": attempt.staged_snapshot_ref,
                            "staged_commit_sha": attempt.staged_commit_sha,
                            "staged_tree_sha": attempt.staged_tree_sha,
                            "boundary_hash": attempt.staged_boundary_hash,
                            "boundary_entries": [
                                entry.model_dump(mode="json")
                                for entry in attempt.staged_boundary_entries
                            ],
                            "cache_authority_hash": attempt.cache_authority_hash,
                            "cache_roots": [
                                RunnerCacheRoot.model_validate(root).model_dump(mode="json")
                                for root in attempt.staged_cache_roots
                                if not isinstance(root, str)
                            ],
                            "cache_status_evidence": [
                                item.model_dump(mode="json")
                                for item in attempt.staged_cache_status_evidence
                            ],
                        }
                    ),
                    context.run_id,
                    make_event,
                    allow_recorded_runner_execution=True,
                )
                if not callback_plan or callback_plan[0].event_type != "callback_accepted":
                    return [make_event(item.event_type, item.payload) for item in callback_plan]
                failure_reason = _work_result_failure_reason(thawed_answer.get("decision"))
                if failure_reason is not None:
                    callback_plan = [
                        item.model_copy(
                            update={"payload": {**item.payload, "reason": failure_reason}}
                        )
                        if item.event_type == "node_state_changed"
                        and item.payload.get("node_id") == attempt.node_id
                        and item.payload.get("new_state") == "failed"
                        else item
                        for item in callback_plan
                    ]
                final_payload = payload.model_dump(
                    mode="json",
                    exclude={
                        "callback_payload",
                        "cache_roots",
                        "decision_base_graph_position",
                        "decision_question_context",
                        "controller_output_records",
                    },
                )
                final_payload.pop("controller_output_records", None)
                final_payload["disposition"] = "finalized_accepted"
                return [
                    make_event("runner_execution_finalized", final_payload),
                    *(make_event(item.event_type, item.payload) for item in callback_plan),
                    *_snapshot_cleanup_events(
                        make_event,
                        attempt,
                        final_snapshot=(
                            payload.final_snapshot_id,
                            payload.final_snapshot_ref,
                            payload.final_tree_sha,
                            payload.final_commit_sha,
                        ),
                        retain_staged_snapshot=_accepted_file_state_owns_staged_snapshot(
                            callback_plan, attempt
                        ),
                    ),
                ]
            if applicability.family == "implementation_plan":
                plan_compilation = compile_implementation_plan(
                    projection,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    answer=cast(dict[str, Any], thawed_answer["semantic_artifact"]),
                )
                if stale := _decision_staleness_reason(
                    events,
                    base_graph_position=cast(int, attempt.observed_graph_position),
                    read_set=plan_compilation.read_set,
                ):
                    raise ValueError(stale)
                patch_plan = apply_patch_command(
                    projection,
                    events,
                    SubmitPatchCommand(
                        patch_id=plan_compilation.patch_id,
                        base_graph_position=cast(int, attempt.observed_graph_position),
                        ops=list(plan_compilation.ops),
                    ),
                    PatchCommandContext(
                        run_id=context.run_id,
                        current_graph_position=context.current_graph_position,
                        proposed_by_node_id=attempt.node_id,
                        actor_role="controller",
                    ),
                    make_event,
                )
                if not patch_plan or patch_plan[0].event_type != "graph_patch_accepted":
                    raise ValueError("implementation plan successor patch is no longer admissible")
                prospective = projection
                positioned_patch: list[EventEnvelope] = []
                for offset, item in enumerate(patch_plan, start=1):
                    positioned = item.model_copy(
                        update={"position": context.current_graph_position + offset}
                    )
                    prospective = reduce_event(prospective, positioned, enforce_relationships=True)
                    positioned_patch.append(positioned)
                callback_plan = apply_callback_command(
                    prospective,
                    [],
                    StageRunnerSubmissionCommand.model_validate(
                        {
                            "node_id": attempt.node_id,
                            "execution_id": attempt.execution_id,
                            "lease_id": attempt.lease_id,
                            "lease_generation": attempt.lease_generation,
                            "base_snapshot_id": (
                                attempt.callback_base_snapshot_id or attempt.baseline_snapshot_id
                            ),
                            "observed_graph_position": (
                                context.current_graph_position + len(positioned_patch)
                            ),
                            "idempotency_key": attempt.idempotency_key,
                            "payload": {
                                "output_records": [
                                    plan_compilation.semantic_record.model_dump(
                                        mode="json", by_alias=True
                                    )
                                ]
                            },
                            "is_mutating": False,
                            "complete_node": True,
                            "new_state": "completed",
                            "staged_snapshot_id": attempt.staged_snapshot_id,
                            "staged_snapshot_ref": attempt.staged_snapshot_ref,
                            "staged_commit_sha": attempt.staged_commit_sha,
                            "staged_tree_sha": attempt.staged_tree_sha,
                            "boundary_hash": attempt.staged_boundary_hash,
                            "boundary_entries": [
                                entry.model_dump(mode="json")
                                for entry in attempt.staged_boundary_entries
                            ],
                            "cache_authority_hash": attempt.cache_authority_hash,
                            "cache_roots": [
                                RunnerCacheRoot.model_validate(root).model_dump(mode="json")
                                for root in attempt.staged_cache_roots
                                if not isinstance(root, str)
                            ],
                            "cache_status_evidence": [
                                item.model_dump(mode="json")
                                for item in attempt.staged_cache_status_evidence
                            ],
                        }
                    ),
                    context.run_id,
                    make_event,
                    allow_recorded_runner_execution=True,
                )
                if not callback_plan or callback_plan[0].event_type != "callback_accepted":
                    return [make_event(item.event_type, item.payload) for item in callback_plan]
                final_payload = payload.model_dump(
                    mode="json",
                    exclude={
                        "callback_payload",
                        "cache_roots",
                        "decision_base_graph_position",
                        "decision_question_context",
                        "controller_output_records",
                    },
                )
                final_payload["disposition"] = "finalized_accepted"
                return [
                    make_event("runner_execution_finalized", final_payload),
                    *(make_event(item.event_type, item.payload) for item in patch_plan),
                    *(make_event(item.event_type, item.payload) for item in callback_plan),
                    *_snapshot_cleanup_events(
                        make_event,
                        attempt,
                        final_snapshot=(
                            payload.final_snapshot_id,
                            payload.final_snapshot_ref,
                            payload.final_tree_sha,
                            payload.final_commit_sha,
                        ),
                        retain_staged_snapshot=False,
                    ),
                ]
            compilation = compile_decision(
                projection,
                node_id=attempt.node_id,
                decision_request_id=request.decision_request_id,
                base_graph_position=cast(int, attempt.observed_graph_position),
                answer=cast(dict[str, Any], thawed_answer["decision"]),
            )
            if stale := _decision_staleness_reason(
                events,
                base_graph_position=cast(int, attempt.observed_graph_position),
                read_set=compilation.read_set,
            ):
                raise ValueError(stale)
            patch_plan = []
            if applicability.family != "verification_decision":
                patch_plan = apply_patch_command(
                    projection,
                    events,
                    SubmitPatchCommand(
                        patch_id=compilation.patch_id,
                        base_graph_position=compilation.base_graph_position,
                        ops=list(compilation.ops),
                    ),
                    PatchCommandContext(
                        run_id=context.run_id,
                        current_graph_position=context.current_graph_position,
                        actor=Actor(
                            kind=ActorKind.CONTROLLER,
                            id="decision-compiler",
                            role="decision-compiler",
                        ),
                        proposed_by_node_id=attempt.node_id,
                        actor_role="planner",
                    ),
                    make_event,
                )
                if not patch_plan or patch_plan[0].event_type != "graph_patch_accepted":
                    raise ValueError("decision consequence patch is no longer admissible")
            prospective = projection
            positioned_patch: list[EventEnvelope] = []
            for offset, item in enumerate(patch_plan, start=1):
                positioned = item.model_copy(
                    update={"position": context.current_graph_position + offset}
                )
                prospective = reduce_event(prospective, positioned, enforce_relationships=True)
                positioned_patch.append(positioned)
            if (
                applicability.family == "batch_decision"
                and compilation.disposition == "proceed"
                and not non_gap_planner_completion_contract_satisfied(prospective, attempt.node_id)
            ):
                raise ValueError(
                    "decision consequence does not satisfy prospective planner completion"
                )
            callback = {
                "node_id": attempt.node_id,
                "execution_id": attempt.execution_id,
                "lease_id": attempt.lease_id,
                "lease_generation": attempt.lease_generation,
                "base_snapshot_id": (
                    attempt.callback_base_snapshot_id or attempt.baseline_snapshot_id
                ),
                "observed_graph_position": (context.current_graph_position + len(positioned_patch)),
                "idempotency_key": attempt.idempotency_key,
                "payload": {
                    "output_records": [
                        record.model_dump(mode="json", by_alias=True)
                        for record in compilation.output_records
                    ]
                },
                "is_mutating": True,
                "complete_node": True,
                "new_state": compilation.completion_state,
            }
            callback_plan = apply_callback_command(
                prospective,
                [],
                StageRunnerSubmissionCommand.model_validate(
                    {
                        **callback,
                        "staged_snapshot_id": attempt.staged_snapshot_id,
                        "staged_snapshot_ref": attempt.staged_snapshot_ref,
                        "staged_commit_sha": attempt.staged_commit_sha,
                        "staged_tree_sha": attempt.staged_tree_sha,
                        "boundary_hash": attempt.staged_boundary_hash,
                        "boundary_entries": [
                            entry.model_dump(mode="json")
                            for entry in attempt.staged_boundary_entries
                        ],
                        "cache_authority_hash": attempt.cache_authority_hash,
                        "cache_roots": [
                            RunnerCacheRoot.model_validate(root).model_dump(mode="json")
                            for root in attempt.staged_cache_roots
                            if not isinstance(root, str)
                        ],
                        "cache_status_evidence": [
                            item.model_dump(mode="json")
                            for item in attempt.staged_cache_status_evidence
                        ],
                    }
                ),
                context.run_id,
                make_event,
                allow_recorded_runner_execution=True,
            )
            if not callback_plan or callback_plan[0].event_type != "callback_accepted":
                return [make_event(item.event_type, item.payload) for item in callback_plan]
            if compilation.failure_reason is not None:
                callback_plan = [
                    item.model_copy(
                        update={
                            "payload": {
                                **item.payload,
                                "reason": compilation.failure_reason,
                            }
                        }
                    )
                    if item.event_type == "node_state_changed"
                    and item.payload.get("node_id") == attempt.node_id
                    and item.payload.get("new_state") == "failed"
                    else item
                    for item in callback_plan
                ]
            final_payload = payload.model_dump(
                mode="json",
                exclude={
                    "callback_payload",
                    "cache_roots",
                    "decision_base_graph_position",
                    "decision_question_context",
                    "controller_output_records",
                },
            )
            final_payload.pop("controller_output_records", None)
            final_payload["disposition"] = "finalized_accepted"
            return [
                make_event("runner_execution_finalized", final_payload),
                *(make_event(item.event_type, item.payload) for item in patch_plan),
                *(make_event(item.event_type, item.payload) for item in callback_plan),
                *_snapshot_cleanup_events(
                    make_event,
                    attempt,
                    final_snapshot=(
                        payload.final_snapshot_id,
                        payload.final_snapshot_ref,
                        payload.final_tree_sha,
                        payload.final_commit_sha,
                    ),
                    retain_staged_snapshot=False,
                ),
            ]
        except (TypeError, ValueError) as exc:
            return _conflict(
                make_event,
                "finalize_runner_execution",
                f"decision finalization rejected: {exc}",
            )
    callback = {
        "node_id": attempt.node_id,
        "execution_id": attempt.execution_id,
        "lease_id": attempt.lease_id,
        "lease_generation": attempt.lease_generation,
        "base_snapshot_id": attempt.callback_base_snapshot_id or attempt.baseline_snapshot_id,
        "observed_graph_position": attempt.observed_graph_position,
        "idempotency_key": attempt.idempotency_key,
        "payload": resolved_callback_payload,
        "is_mutating": attempt.is_mutating,
        "complete_node": attempt.complete_node,
        "new_state": attempt.new_state,
    }
    # This dry run owns the existing callback/lease/run/node and output-contract
    # validation.  Never publish a finalization fact until every callback effect
    # is known to be accepted.
    callback_plan = apply_callback_command(
        projection,
        events,
        StageRunnerSubmissionCommand.model_validate(
            {
                **callback,
                "staged_snapshot_id": attempt.staged_snapshot_id,
                "staged_snapshot_ref": attempt.staged_snapshot_ref,
                "staged_commit_sha": attempt.staged_commit_sha,
                "staged_tree_sha": attempt.staged_tree_sha,
                "boundary_hash": attempt.staged_boundary_hash,
                "boundary_entries": [
                    entry.model_dump(mode="json") for entry in attempt.staged_boundary_entries
                ],
                "cache_authority_hash": attempt.cache_authority_hash,
                "cache_roots": [
                    RunnerCacheRoot.model_validate(root).model_dump(mode="json")
                    for root in attempt.staged_cache_roots
                    if not isinstance(root, str)
                ],
                "cache_status_evidence": [
                    item.model_dump(mode="json") for item in attempt.staged_cache_status_evidence
                ],
            }
        ),
        context.run_id,
        make_event,
        allow_recorded_runner_execution=True,
    )
    if not callback_plan or callback_plan[0].event_type != "callback_accepted":
        return [make_event(item.event_type, item.payload) for item in callback_plan]
    # Finalization precedes every externally visible callback effect atomically.
    final_payload = payload.model_dump(
        mode="json",
        exclude={
            "callback_payload",
            "cache_roots",
            "decision_base_graph_position",
            "decision_question_context",
            "controller_output_records",
        },
    )
    final_payload.pop("controller_output_records", None)
    final_payload["disposition"] = "finalized_accepted"
    staged_snapshot_transferred = _accepted_file_state_owns_staged_snapshot(callback_plan, attempt)
    return [
        make_event("runner_execution_finalized", final_payload),
        *(make_event(item.event_type, item.payload) for item in callback_plan),
        *_snapshot_cleanup_events(
            make_event,
            attempt,
            final_snapshot=(
                payload.final_snapshot_id,
                payload.final_snapshot_ref,
                payload.final_tree_sha,
                payload.final_commit_sha,
            ),
            retain_staged_snapshot=staged_snapshot_transferred,
        ),
    ]


def handle_witness_runner_completion(
    invocation: CommandInvocation,
    payload: WitnessRunnerCompletionCommand,
) -> list[EventEnvelope]:
    """Record runner success and its final boundary before acceptance."""

    projection = invocation.projection
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del command_type, context, clock, id_gen
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, "witness_runner_completion", reason)
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(
            make_event,
            "witness_runner_completion",
            "unknown or incompatible staged execution",
        )
    if attempt.state in {"completion_witnessed", "recovery_requested", "recovered"}:
        return (
            []
            if _witness_matches_attempt(attempt, payload)
            else _conflict(
                make_event,
                "witness_runner_completion",
                "runner completion witness conflicts",
            )
        )
    if attempt.state == "finalized":
        return (
            []
            if _witness_matches_attempt(attempt, payload)
            else _conflict(
                make_event,
                "witness_runner_completion",
                "runner completion witness conflicts with finalization",
            )
        )
    if attempt.state != "submission_staged":
        return _conflict(
            make_event,
            "witness_runner_completion",
            "execution submission is not staged",
        )
    staged_identity_matches = (
        attempt.payload_hash == payload.staged_payload_hash
        and attempt.payload_size_bytes == payload.staged_payload_size_bytes
        and attempt.staged_snapshot_id == payload.staged_snapshot_id
        and attempt.staged_snapshot_ref == payload.staged_snapshot_ref
        and attempt.staged_commit_sha == payload.staged_commit_sha
        and attempt.staged_tree_sha == payload.staged_tree_sha
        and attempt.staged_boundary_hash == payload.staged_boundary_hash
        and attempt.close_request_id == payload.close_request_id
    )
    if not staged_identity_matches:
        return _conflict(
            make_event,
            "witness_runner_completion",
            "staged payload or snapshot identity does not match",
        )
    witness_payload = payload.model_dump(
        mode="json",
        exclude={
            "callback_payload",
            "cache_roots",
            "decision_base_graph_position",
            "decision_question_context",
            "controller_output_records",
        },
    )
    witness_payload.pop("controller_output_records", None)
    witness_payload["disposition"] = "completion_witnessed"
    witnessed = make_event("runner_completion_witnessed", witness_payload)
    if attempt.staged_boundary_hash == payload.boundary_hash:
        return [witnessed]
    recovery_paths = _recovery_paths(attempt, payload)
    if not recovery_paths:
        return _conflict(
            make_event,
            "witness_runner_completion",
            "boundary mismatch has no manifest delta",
        )
    require_recordable_recovery(recovery_paths)
    recovery_id = f"recovery:{payload.execution_id}:{attempt.staged_boundary_hash}"
    return [
        witnessed,
        make_event(
            "runner_boundary_mismatch",
            {
                "execution_id": payload.execution_id,
                "node_id": payload.node_id,
                "lease_id": payload.lease_id,
                "lease_generation": payload.lease_generation,
                "staged_boundary_hash": attempt.staged_boundary_hash,
                "final_boundary_hash": payload.boundary_hash,
                "final_tree_sha": payload.final_tree_sha,
                "final_snapshot_id": payload.final_snapshot_id,
                "final_snapshot_ref": payload.final_snapshot_ref,
                "final_commit_sha": payload.final_commit_sha,
                "final_boundary_entries": [
                    entry.model_dump(mode="json") for entry in payload.boundary_entries
                ],
                "cache_authority_hash": payload.cache_authority_hash,
                "cache_status_evidence": payload.cache_status_evidence,
                "reason": "boundary_mismatch",
            },
        ),
        make_event(
            "runner_recovery_requested",
            {
                "execution_id": payload.execution_id,
                "recovery_id": recovery_id,
                "node_id": attempt.node_id,
                "lease_id": attempt.lease_id,
                "lease_generation": attempt.lease_generation,
                "reason": "boundary_mismatch",
                "max_attempts": node_max_attempts_view(projection).get(attempt.node_id, 0),
                "baseline_snapshot_id": attempt.baseline_snapshot_id,
                "baseline_tree_sha": attempt.baseline_tree_sha,
                "final_tree_sha": payload.final_tree_sha,
                "final_snapshot_id": payload.final_snapshot_id,
                "final_snapshot_ref": payload.final_snapshot_ref,
                "final_commit_sha": payload.final_commit_sha,
                "final_boundary_hash": payload.boundary_hash,
                "final_boundary_entries": [
                    entry.model_dump(mode="json") for entry in payload.boundary_entries
                ],
                "cache_authority_hash": payload.cache_authority_hash,
                "cache_status_evidence": payload.cache_status_evidence,
                "paths": recovery_paths,
            },
        ),
    ]


def _final_boundary_matches_attempt(attempt: Any, payload: Any) -> bool:
    return (
        attempt.final_snapshot_id == payload.final_snapshot_id
        and attempt.final_snapshot_ref == payload.final_snapshot_ref
        and attempt.final_commit_sha == payload.final_commit_sha
        and attempt.final_tree_sha == payload.final_tree_sha
        and attempt.final_boundary_hash == payload.boundary_hash
        and tuple(attempt.final_boundary_entries) == tuple(payload.boundary_entries)
        and attempt.final_cache_roots == tuple(payload.cache_roots)
        and attempt.final_cache_status_evidence == tuple(payload.cache_status_evidence)
        and attempt.cache_authority_hash == payload.cache_authority_hash
    )


def _witness_matches_attempt(attempt: Any, payload: WitnessRunnerCompletionCommand) -> bool:
    return (
        attempt.payload_hash == payload.staged_payload_hash
        and attempt.payload_size_bytes == payload.staged_payload_size_bytes
        and attempt.staged_snapshot_id == payload.staged_snapshot_id
        and attempt.staged_snapshot_ref == payload.staged_snapshot_ref
        and attempt.staged_commit_sha == payload.staged_commit_sha
        and attempt.staged_tree_sha == payload.staged_tree_sha
        and attempt.staged_boundary_hash == payload.staged_boundary_hash
        and attempt.runner_return_kind == payload.runner_return_kind
        and attempt.close_request_id == payload.close_request_id
        and _final_boundary_matches_attempt(attempt, payload)
    )


def _accepted_file_state_owns_staged_snapshot(
    callback_plan: list[EventEnvelope], attempt: Any
) -> bool:
    """Return whether durable accepted output takes exact staged-ref ownership.

    The accepted ``file_state_accepted`` event is the durable owner.  Equality
    includes the private ref and both Git object identities, preventing a
    same-tree alias or foreign ref from suppressing managed cleanup.
    """
    for event in callback_plan:
        if event.event_type != "file_state_accepted":
            continue
        record = FileStateRecord.model_validate(event.payload)
        git = record.git
        if (
            record.snapshot_id == attempt.staged_snapshot_id
            and git is not None
            and git.ref == attempt.staged_snapshot_ref
            and git.commit_sha == attempt.staged_commit_sha
            and git.tree_sha == attempt.staged_tree_sha
        ):
            return True
    return False


def _recovery_paths(attempt: Any, final: FinalizeRunnerExecutionCommand) -> list[str]:
    """Derive recovery authority from all persisted boundary preimages."""
    return list(
        derive_recovery_paths(
            attempt.baseline_entries,
            attempt.staged_boundary_entries,
            final.boundary_entries,
            _authorized_roots(attempt, final.cache_roots),
            attempt.legacy_cache_root_paths,
        )
    )


def handle_request_runner_recovery(
    invocation: CommandInvocation,
    payload: RequestRunnerRecoveryCommand,
) -> list[EventEnvelope]:
    """Request durable restore after no-submit, failure, exception, or cancellation."""

    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, context, clock, id_gen
    if reason := _authority_reason(projection, payload):
        return _conflict(make_event, "request_runner_recovery", reason)
    effective_max_attempts = node_max_attempts_view(projection).get(payload.node_id)
    if effective_max_attempts is None:
        effective_max_attempts = payload.max_attempts
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or not _same_identity(attempt, payload):
        return _conflict(make_event, "request_runner_recovery", "unknown execution baseline")
    if payload.max_attempts > effective_max_attempts:
        reason = (
            "recovery request conflicts"
            if attempt.state == "recovery_requested"
            else "max_attempts differs from the node execution budget"
        )
        return _conflict(make_event, "request_runner_recovery", reason)
    if payload.max_attempts > 0:
        effective_max_attempts = payload.max_attempts
    if attempt.state not in {"baseline_captured", "submission_staged", "completion_witnessed"}:
        if attempt.state == "recovery_requested":
            paths = _request_recovery_paths(attempt, payload)
            recovery_id = f"recovery:{payload.execution_id}:{payload.reason}"
            # The baseline identity is persisted on the attempt; keep this
            # explicit rather than treating a repeated recovery request as an
            # unconditional no-op.
            same = (
                attempt.recovery_id == recovery_id
                and attempt.recovery_reason == payload.reason
                and attempt.recovery_error_detail == payload.error_detail
                and attempt.recovery_first_error_detail == payload.first_error_detail
                and attempt.recovery_max_attempts == effective_max_attempts
                and attempt.retry_after_recovery == payload.retry_after_recovery
                and attempt.node_id == payload.node_id
                and attempt.lease_id == payload.lease_id
                and attempt.lease_generation == payload.lease_generation
                and attempt.recovery_snapshot_id == payload.recovery_snapshot_id
                and attempt.recovery_snapshot_ref == payload.recovery_snapshot_ref
                and attempt.recovery_commit_sha == payload.recovery_commit_sha
                and attempt.final_tree_sha == payload.final_tree_sha
                and attempt.final_boundary_hash == payload.boundary_hash
                and attempt.final_boundary_entries == tuple(payload.boundary_entries)
                and attempt.recovery_paths == tuple(paths)
                and attempt.recovery_scope == payload.recovery_scope
            )
            if same:
                return []
            return _conflict(make_event, "request_runner_recovery", "recovery request conflicts")
        return _conflict(make_event, "request_runner_recovery", "execution is already terminal")
    paths = _request_recovery_paths(attempt, payload)
    require_recordable_recovery(paths)
    # A runner which made no observable filesystem change still needs its lease
    # released through the durable recovery completion path.  Restoring no paths
    # is an idempotent proof of that cleanup.
    recovery_id = f"recovery:{payload.execution_id}:{payload.reason}"
    return [
        make_event(
            "runner_recovery_requested",
            {
                "execution_id": payload.execution_id,
                "recovery_id": recovery_id,
                "node_id": attempt.node_id,
                "lease_id": attempt.lease_id,
                "lease_generation": attempt.lease_generation,
                "reason": payload.reason,
                "error_detail": payload.error_detail,
                "first_error_detail": payload.first_error_detail,
                "max_attempts": effective_max_attempts,
                "retry_after_recovery": payload.retry_after_recovery,
                "recovery_snapshot_id": payload.recovery_snapshot_id,
                "recovery_snapshot_ref": payload.recovery_snapshot_ref,
                "recovery_commit_sha": payload.recovery_commit_sha,
                "baseline_snapshot_id": attempt.baseline_snapshot_id,
                "baseline_tree_sha": attempt.baseline_tree_sha,
                "final_tree_sha": payload.final_tree_sha,
                "final_boundary_hash": payload.boundary_hash,
                "final_boundary_entries": [
                    entry.model_dump(mode="json") for entry in payload.boundary_entries
                ],
                "cache_authority_hash": payload.cache_authority_hash,
                "cache_status_evidence": payload.cache_status_evidence,
                "paths": paths,
                "recovery_scope": payload.recovery_scope,
            },
        )
    ]


def _request_recovery_paths(attempt: Any, payload: RequestRunnerRecoveryCommand) -> list[str]:
    """Use compact full-baseline scope instead of serializing overflow paths."""
    if payload.recovery_scope == "full_baseline":
        return []
    return list(
        derive_recovery_paths(
            attempt.baseline_entries,
            attempt.staged_boundary_entries,
            payload.boundary_entries,
            _authorized_roots(attempt, payload.observed_cache_roots),
            attempt.legacy_cache_root_paths,
        )
    )


def handle_complete_runner_recovery(
    invocation: CommandInvocation,
    payload: CompleteRunnerRecoveryCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, context, clock, id_gen
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if attempt is None or attempt.recovery_id != payload.recovery_id:
        return _conflict(make_event, "complete_runner_recovery", "unknown recovery")
    if attempt.state == "recovered":
        if (
            payload.node_id == attempt.node_id
            and payload.lease_id == attempt.lease_id
            and payload.lease_generation == attempt.lease_generation
            and payload.baseline_snapshot_id == attempt.baseline_snapshot_id
            and payload.baseline_tree_sha == attempt.baseline_tree_sha
            and tuple(payload.requested_paths) == attempt.recovery_paths
            and tuple(payload.restored_paths) == attempt.restored_paths
            and tuple(payload.removed_paths) == attempt.removed_paths
            and payload.proof_hash == attempt.recovery_proof_hash
            and payload.recovery_scope == attempt.recovery_scope
        ):
            return []
        return _conflict(make_event, "complete_runner_recovery", "recovery completion conflicts")
    if attempt.state != "recovery_requested":
        return _conflict(make_event, "complete_runner_recovery", "recovery is not pending")
    if (
        payload.node_id != attempt.node_id
        or payload.lease_id != attempt.lease_id
        or payload.lease_generation != attempt.lease_generation
        or payload.baseline_snapshot_id != attempt.baseline_snapshot_id
        or payload.baseline_tree_sha != attempt.baseline_tree_sha
        or tuple(payload.requested_paths) != attempt.recovery_paths
        or payload.recovery_scope != attempt.recovery_scope
        or payload.proof_hash
        != recovery_proof_hash(
            execution_id=payload.execution_id,
            recovery_id=payload.recovery_id,
            node_id=payload.node_id,
            lease_id=payload.lease_id,
            lease_generation=payload.lease_generation,
            baseline_snapshot_id=payload.baseline_snapshot_id,
            baseline_tree_sha=payload.baseline_tree_sha,
            requested_paths=tuple(payload.requested_paths),
            restored_paths=tuple(payload.restored_paths),
            removed_paths=tuple(payload.removed_paths),
            recovery_scope=payload.recovery_scope,
        )
    ):
        return _conflict(make_event, "complete_runner_recovery", "recovery proof conflicts")
    lifecycle_events = [
        make_event(
            "lease_revoked",
            LeaseRevokedPayload(
                lease_id=attempt.lease_id,
                node_id=attempt.node_id,
                generation=attempt.lease_generation,
                execution_id=attempt.execution_id,
                trigger="runner_recovery_completed",
                reason=attempt.recovery_reason,
            ).model_dump(mode="json", exclude_none=True),
        )
    ]
    if run_state(projection) in {"cancelling", "cancelled"}:
        # Cancellation has already disposed the node.  Recovery still owes
        # the exact physical restore and receipt, but cannot retry or replace
        # the cancelled outcome with a failure from its older recovery reason.
        lease = lease_by_id(projection, attempt.lease_id)
        if lease is not None and lease.state != "active":
            lifecycle_events.clear()
        return _runner_recovery_completion_events(make_event, attempt, payload, lifecycle_events)
    semantic_correction_reason = _semantic_correction_rejection_reason(projection, attempt)
    semantic_correction = attempt.recovery_reason in {
        "submission_format_rejected",
        "candidate_check_failed",
    }
    try:
        decision_v1_recovery = (
            resolve_decision_applicability(projection, attempt.node_id) is not None
        )
    except ValueError:
        # Malformed decision authority is not evidence of legacy applicability.
        # Fail closed so recovery cannot gain either the legacy accepted-patch
        # shortcut or another model execution from an invalid binding.
        decision_v1_recovery = True
    legacy_completion_shortcut = not decision_v1_recovery
    retryable_recovery = (
        (attempt.recovery_reason == "boundary_mismatch" and legacy_completion_shortcut)
        or (
            attempt.recovery_reason
            in {
                "runner_died",
                "staged_artifact_missing",
                "staged_artifact_corrupt",
            }
            and legacy_completion_shortcut
        )
        or (
            attempt.recovery_reason == "invalid_planner_proposal"
            and attempt.retry_after_recovery
            and legacy_completion_shortcut
            and semantic_correction_reason is None
        )
        or (
            semantic_correction
            and attempt.retry_after_recovery
            and semantic_correction_reason is None
        )
        or (attempt.recovery_reason == "cancelled" and attempt.retry_after_recovery)
    )
    clarification_resume = (
        attempt.recovery_reason == "cancelled"
        and attempt.retry_after_recovery
        and attempt.recovery_error_detail == "awaiting_user_input"
    )
    if attempt.recovery_reason == "validation_environment_blocked":
        reason = attempt.recovery_error_detail or "submission validation environment blocked"
        lifecycle_events.extend(
            [
                make_event(
                    "output_record_accepted",
                    failure_record_payload(
                        node_id=attempt.node_id,
                        phase="submission",
                        failure_class="infrastructure_failure",
                        error_class="validation_environment_blocked",
                        retryable=False,
                        lease_id=attempt.lease_id,
                        execution_id=attempt.execution_id,
                        generation=attempt.lease_generation,
                        reason=reason,
                        metadata={
                            "rejected_candidate_snapshot_id": attempt.recovery_snapshot_id,
                            "rejected_candidate_snapshot_ref": attempt.recovery_snapshot_ref,
                        },
                    ),
                ),
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "failed",
                        "trigger": "validation_environment_blocked",
                        "reason": reason,
                    },
                ),
            ]
        )
    elif attempt.recovery_reason in {
        "submission_repair_exhausted",
        "invalid_planner_proposal",
    } and (
        not attempt.retry_after_recovery
        or (
            attempt.recovery_reason == "invalid_planner_proposal"
            and semantic_correction_reason is not None
        )
    ):
        reason = (
            semantic_correction_reason
            or attempt.recovery_error_detail
            or "submission repair exhausted"
        )
        error_class = (
            "invalid_planner_proposal"
            if attempt.recovery_reason == "invalid_planner_proposal"
            else "submission_repair_exhausted"
        )
        lifecycle_events.extend(
            [
                make_event(
                    "output_record_accepted",
                    failure_record_payload(
                        node_id=attempt.node_id,
                        phase="submission",
                        failure_class="invalid_plan_failure",
                        error_class=error_class,
                        retryable=False,
                        lease_id=attempt.lease_id,
                        execution_id=attempt.execution_id,
                        generation=attempt.lease_generation,
                        reason=reason,
                    ),
                ),
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "failed",
                        "trigger": error_class,
                        "reason": reason,
                    },
                ),
            ]
        )
    elif semantic_correction and (
        not attempt.retry_after_recovery or semantic_correction_reason is not None
    ):
        semantic_correction_reason = (
            semantic_correction_reason or "semantic correction was not authorized"
        )
        attempt_number = effective_node_attempt_number(
            node_attempts_view(projection).get(attempt.node_id)
        )
        max_attempts = attempt.recovery_max_attempts or node_max_attempts_view(projection).get(
            attempt.node_id, 0
        )
        lifecycle_events.extend(
            [
                make_event(
                    "output_record_accepted",
                    failure_record_payload(
                        node_id=attempt.node_id,
                        phase="recovery",
                        failure_class="invalid_plan_failure",
                        error_class="semantic_correction_not_authorized",
                        retryable=False,
                        lease_id=attempt.lease_id,
                        execution_id=attempt.execution_id,
                        generation=attempt.lease_generation,
                        reason=semantic_correction_reason,
                        metadata={
                            "attempt_number": attempt_number,
                            "max_attempts": max_attempts,
                        },
                    ),
                ),
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "failed",
                        "trigger": "semantic_correction_not_authorized",
                        "reason": semantic_correction_reason,
                    },
                ),
            ]
        )
    elif (
        attempt.recovery_reason
        in {
            "runner_died",
            "staged_artifact_missing",
            "staged_artifact_corrupt",
            "cancelled",
        }
        and not retryable_recovery
    ):
        failure_reason = (
            attempt.recovery_error_detail or attempt.recovery_reason or "runner execution failed"
        )
        lifecycle_events.extend(
            [
                make_event(
                    "output_record_accepted",
                    failure_record_payload(
                        node_id=attempt.node_id,
                        phase="execution",
                        failure_class="infrastructure_failure",
                        error_class=attempt.recovery_reason or "runner_died",
                        retryable=False,
                        lease_id=attempt.lease_id,
                        execution_id=attempt.execution_id,
                        generation=attempt.lease_generation,
                        reason=failure_reason,
                    ),
                ),
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "failed",
                        "trigger": "runner_recovery_terminal",
                        "reason": failure_reason,
                    },
                ),
            ]
        )
    elif retryable_recovery:
        attempt_number = effective_node_attempt_number(
            node_attempts_view(projection).get(attempt.node_id)
        )
        max_attempts = attempt.recovery_max_attempts or node_max_attempts_view(projection).get(
            attempt.node_id, 0
        )
        if clarification_resume:
            lifecycle_events.extend(
                [
                    make_event(
                        "runtime_retry_scheduled",
                        {
                            "node_id": attempt.node_id,
                            "lease_id": attempt.lease_id,
                            "generation": attempt.lease_generation,
                            "policy": "v1_resume_same_attempt_after_clarification",
                            "reason": "awaiting_user_input",
                        },
                    ),
                    make_event(
                        "node_state_changed",
                        {
                            "node_id": attempt.node_id,
                            "new_state": "ready",
                            "trigger": "clarification_resume_scheduled",
                            "attempt_number": attempt_number,
                        },
                    ),
                ]
            )
        elif (
            attempt.recovery_reason == "runner_died"
            and legacy_completion_shortcut
            and non_gap_planner_completion_contract_satisfied(projection, attempt.node_id)
        ):
            lifecycle_events.append(
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "completed",
                        "trigger": "accepted_graph_patch_before_agent_death",
                    },
                )
            )
        elif max_attempts > 0 and attempt_number >= max_attempts:
            failure_reason = (
                attempt.recovery_error_detail or attempt.recovery_reason or "max_attempts_exhausted"
            )
            if attempt.recovery_reason == "invalid_planner_proposal":
                lifecycle_events.append(
                    make_event(
                        "output_record_accepted",
                        failure_record_payload(
                            node_id=attempt.node_id,
                            phase="planning",
                            failure_class="invalid_plan_failure",
                            error_class="invalid_planner_proposal",
                            retryable=False,
                            lease_id=attempt.lease_id,
                            execution_id=attempt.execution_id,
                            generation=attempt.lease_generation,
                            reason=failure_reason,
                            metadata={
                                "attempt_number": attempt_number,
                                "max_attempts": max_attempts,
                            },
                        ),
                    )
                )
            lifecycle_events.append(
                make_event(
                    "node_state_changed",
                    {
                        "node_id": attempt.node_id,
                        "new_state": "failed",
                        "trigger": (
                            "invalid_planner_execution_limit_exhausted"
                            if attempt.recovery_reason == "invalid_planner_proposal"
                            else "max_attempts_exhausted"
                        ),
                        "reason": failure_reason,
                        "attempt_number": attempt_number,
                        "max_attempts": max_attempts,
                    },
                )
            )
        else:
            next_attempt_number = attempt_number + 1
            lifecycle_events.extend(
                [
                    make_event(
                        "runtime_retry_scheduled",
                        {
                            "node_id": attempt.node_id,
                            "lease_id": attempt.lease_id,
                            "generation": attempt.lease_generation,
                            "policy": "v1_requeue_same_node_after_agent_death",
                            "reason": attempt.recovery_reason,
                        },
                    ),
                    make_event(
                        "node_state_changed",
                        {
                            "node_id": attempt.node_id,
                            "new_state": "ready",
                            "trigger": "runner_recovery_completed_retry_scheduled",
                            "attempt_number": next_attempt_number,
                        },
                    ),
                ]
            )
    return _runner_recovery_completion_events(make_event, attempt, payload, lifecycle_events)


def _runner_recovery_completion_events(
    make_event: EventFactory,
    attempt: Any,
    payload: CompleteRunnerRecoveryCommand,
    lifecycle_events: list[EventEnvelope],
) -> list[EventEnvelope]:
    return [
        make_event(
            "runner_recovery_completed",
            {
                **payload.model_dump(mode="json"),
                "disposition": _recovery_completion_disposition(attempt),
            },
        ),
        *lifecycle_events,
        # A recovered candidate remains operator-inspectable. Its exact staged
        # ref and CAS identity are retained; only a later explicit disposition
        # policy may garbage-collect them.
        *_snapshot_cleanup_events(
            make_event,
            attempt,
            retain_staged_snapshot=True,
            retain_recovery_snapshot=attempt.recovery_reason
            in {
                "submission_format_rejected",
                "candidate_check_failed",
                "validation_environment_blocked",
            },
            retain_baseline_snapshot=(attempt.recovery_reason == "validation_environment_blocked"),
        ),
    ]


def _recovery_completion_disposition(attempt: Any) -> str:
    if attempt.recovery_reason == "staged_artifact_missing":
        return "restored_artifact_missing"
    if attempt.recovery_reason == "staged_artifact_corrupt":
        return "restored_artifact_corrupt"
    if attempt.runner_return_kind in {"successful_return", "terminal_answer_completed"}:
        return "restored_boundary_mismatch"
    return "restored_unwitnessed"


def _semantic_correction_rejection_reason(
    projection: GraphProjection,
    attempt: Any,
) -> str | None:
    """Require durable evidence and an applicable candidate before retrying.

    ``retry_after_recovery`` is an instruction from the runtime, not authority
    to create corrective work by itself. The recovery event must carry a
    bounded diagnostic and the exact candidate snapshot that it describes.
    """
    if attempt.recovery_reason not in {
        "submission_format_rejected",
        "candidate_check_failed",
        "invalid_planner_proposal",
    }:
        return None
    if (
        not isinstance(attempt.recovery_error_detail, str)
        or not attempt.recovery_error_detail.strip()
    ):
        return "semantic correction requires diagnostic evidence"
    candidate_identity = (
        attempt.recovery_snapshot_id,
        attempt.recovery_snapshot_ref,
        attempt.recovery_commit_sha,
        attempt.final_tree_sha,
    )
    if not all(isinstance(value, str) and value for value in candidate_identity):
        return "semantic correction requires a retained candidate input"
    if attempt.recovery_reason == "candidate_check_failed":
        staged_identity = (
            attempt.staged_snapshot_id,
            attempt.staged_snapshot_ref,
            attempt.staged_commit_sha,
            attempt.staged_tree_sha,
        )
        if not all(isinstance(value, str) and value for value in staged_identity):
            return "candidate correction requires the staged candidate input"
    if not decision_recovery_uses_legacy_contract(projection, attempt.node_id):
        if (
            attempt.recovery_reason == "submission_format_rejected"
            and not attempt.retry_after_recovery
        ):
            try:
                decision = resolve_decision_applicability(projection, attempt.node_id)
            except (TypeError, ValueError):
                decision = None
            if decision is not None:
                return (
                    "Decision submission was rejected; another execution is not authorized. "
                    f"Original rejection: {attempt.recovery_error_detail}"
                )
        return "semantic correction has no applicable decision contract"
    return None


def handle_resolve_validation_environment_blockage(
    invocation: CommandInvocation,
    payload: ResolveValidationEnvironmentBlockageCommand,
) -> list[EventEnvelope]:
    """Authorize one exact operator-selected continuation snapshot."""

    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, clock, id_gen
    actor = context.actor
    if actor is None or actor.kind.value != "human" or actor.role != "operator":
        return _conflict(
            make_event, "resolve_validation_environment_blockage", "operator authority required"
        )
    if payload.expected_graph_position != context.current_graph_position:
        return _conflict(
            make_event,
            "resolve_validation_environment_blockage",
            "expected graph position does not match current position",
        )
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    if (
        attempt is None
        or attempt.node_id != payload.node_id
        or attempt.recovery_id != payload.recovery_id
        or attempt.state != "recovered"
        or attempt.recovery_reason != "validation_environment_blocked"
    ):
        return _conflict(
            make_event,
            "resolve_validation_environment_blockage",
            "blocked execution recovery identity does not match",
        )
    if any(
        lease.node_id == payload.node_id and lease.state in {"active", "suspended"}
        for lease in leases_view(projection).values()
    ):
        return _conflict(
            make_event,
            "resolve_validation_environment_blockage",
            "node still has an active or suspended lease",
        )
    resolution_id = f"validation-resolution:{payload.recovery_id}:{payload.snapshot_selection}"
    if attempt.continuation_resolution_id is not None:
        if (
            attempt.continuation_resolution_id == resolution_id
            and attempt.continuation_snapshot_selection == payload.snapshot_selection
        ):
            return []
        return _conflict(
            make_event,
            "resolve_validation_environment_blockage",
            "blockage already has a different resolution",
        )
    if payload.snapshot_selection == "baseline":
        identity = (
            attempt.baseline_snapshot_id,
            attempt.baseline_snapshot_ref,
            attempt.baseline_commit_sha,
            attempt.baseline_tree_sha,
        )
    else:
        identity = (
            attempt.recovery_snapshot_id,
            attempt.recovery_snapshot_ref,
            attempt.recovery_commit_sha,
            attempt.final_tree_sha,
        )
    if not all(isinstance(value, str) and value for value in identity):
        return _conflict(
            make_event,
            "resolve_validation_environment_blockage",
            "selected continuation snapshot is not durably retained",
        )
    snapshot_id, snapshot_ref, commit_sha, tree_sha = cast(tuple[str, str, str, str], identity)
    return [
        make_event(
            "validation_environment_blockage_resolution_requested",
            {
                "resolution_id": resolution_id,
                "node_id": payload.node_id,
                "execution_id": payload.execution_id,
                "recovery_id": payload.recovery_id,
                "snapshot_selection": payload.snapshot_selection,
                "snapshot_id": snapshot_id,
                "snapshot_ref": snapshot_ref,
                "commit_sha": commit_sha,
                "tree_sha": tree_sha,
            },
        )
    ]


def handle_complete_validation_environment_blockage_resolution(
    invocation: CommandInvocation,
    payload: CompleteValidationEnvironmentBlockageResolutionCommand,
) -> list[EventEnvelope]:
    """Make a restored, identity-checked continuation ready exactly once."""

    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, context, clock, id_gen
    attempt = execution_attempts_view(projection).get(payload.execution_id)
    identity = (
        payload.resolution_id,
        payload.snapshot_selection,
        payload.snapshot_id,
        payload.snapshot_ref,
        payload.commit_sha,
        payload.tree_sha,
    )
    if attempt is None or identity != (
        attempt.continuation_resolution_id,
        attempt.continuation_snapshot_selection,
        attempt.continuation_snapshot_id,
        attempt.continuation_snapshot_ref,
        attempt.continuation_commit_sha,
        attempt.continuation_tree_sha,
    ):
        return _conflict(
            make_event,
            "complete_validation_environment_blockage_resolution",
            "continuation restoration identity does not match",
        )
    if attempt.continuation_resolution_status == "completed":
        return []
    node = projection.nodes.get(payload.node_id)
    if node is None:
        return _conflict(
            make_event,
            "complete_validation_environment_blockage_resolution",
            "continuation node is missing",
        )
    next_attempt = (
        effective_node_attempt_number(node_attempts_view(projection).get(payload.node_id)) + 1
    )
    return [
        make_event(
            "validation_environment_blockage_resolved",
            payload.model_dump(mode="json"),
        ),
        make_event(
            "node_authority_changed",
            {
                "node_id": payload.node_id,
                "authority": (
                    node.spec.authority.model_dump(mode="json")
                    if node.spec.authority is not None
                    else None
                ),
                "resource_claims": [
                    item.model_dump(mode="json") for item in node.spec.resource_claims
                ],
                "allowed_actions": list(node.spec.allowed_actions),
                "preconditions": list(node.spec.preconditions),
                "base_snapshot_selection": "explicit_snapshot",
                "base_snapshot_candidate_id": payload.snapshot_id,
            },
        ),
        make_event(
            "node_state_changed",
            {
                "node_id": payload.node_id,
                "new_state": "ready",
                "trigger": "validation_environment_blockage_resolved",
                "attempt_number": next_attempt,
            },
        ),
    ]


def _snapshot_cleanup_events(
    make_event: Any,
    attempt: Any,
    *,
    final_snapshot: tuple[str, str | None, str, str | None] | None = None,
    retain_staged_snapshot: bool = False,
    retain_recovery_snapshot: bool = False,
    retain_baseline_snapshot: bool = False,
) -> list[EventEnvelope]:
    """Plan exact owned-ref deletion after its last recovery use.

    A missing ref marks pre-ownership history and is intentionally never
    guessed.  Every emitted cleanup fact includes the full lease identity and
    expected tree, allowing the worker to delete only the ref this execution
    created even when another execution captured an identical commit.
    """
    snapshots: list[tuple[str, str, str | None, str | None, str | None]] = []
    if not retain_baseline_snapshot:
        snapshots.append(
            (
                "baseline",
                attempt.baseline_snapshot_id,
                attempt.baseline_snapshot_ref,
                attempt.baseline_tree_sha,
                attempt.baseline_commit_sha,
            )
        )
    if not retain_staged_snapshot:
        snapshots.append(
            (
                "staged",
                attempt.staged_snapshot_id,
                attempt.staged_snapshot_ref,
                attempt.staged_tree_sha,
                attempt.staged_commit_sha,
            )
        )
    if final_snapshot is not None:
        snapshots.append(("final", *final_snapshot))
    else:
        snapshots.append(
            (
                "final",
                attempt.final_snapshot_id,
                attempt.final_snapshot_ref,
                attempt.final_tree_sha,
                attempt.final_commit_sha,
            )
        )
    # Recovery snapshots are intentionally absent until recovery completion;
    # baseline remains available to the restorer until that same transaction.
    recovery_id = getattr(attempt, "recovery_snapshot_id", None)
    recovery_ref = getattr(attempt, "recovery_snapshot_ref", None)
    if recovery_id is not None and not retain_recovery_snapshot:
        snapshots.append(
            (
                "recovery",
                recovery_id,
                recovery_ref,
                attempt.final_tree_sha,
                attempt.recovery_commit_sha,
            )
        )
    events: list[EventEnvelope] = []
    for role, snapshot_id, snapshot_ref, tree_sha, commit_sha in snapshots:
        if not all(
            isinstance(value, str) and value
            for value in (snapshot_id, snapshot_ref, tree_sha, commit_sha)
        ):
            continue
        events.append(
            make_event(
                "cleanup_requested",
                {
                    "cleanup_id": f"runner-snapshot:{attempt.execution_id}:{role}",
                    "snapshot_id": snapshot_id,
                    "snapshot_ref": snapshot_ref,
                    "tree_sha": tree_sha,
                    "commit_sha": commit_sha,
                    "node_id": attempt.node_id,
                    "lease_id": attempt.lease_id,
                    "lease_generation": attempt.lease_generation,
                    "snapshot_role": role,
                    "reason": "managed_runner_boundary_no_longer_needed",
                    "execution_id": attempt.execution_id,
                },
            )
        )
    return events


def _cleanup_requested_event(
    projection: GraphProjection,
    cleanup_id: str,
) -> Any | None:
    return cleanup_requested_events_view(projection).get(cleanup_id)


def _cleanup_applied_exists(projection: GraphProjection, cleanup_id: str) -> bool:
    return cleanup_applied_ids_view(projection).get(cleanup_id) is True


def handle_record_managed_snapshot_cleanup_applied(
    invocation: CommandInvocation,
    payload: RecordManagedSnapshotCleanupAppliedCommand,
) -> list[EventEnvelope]:
    projection = invocation.projection
    events = invocation.events
    command_type = invocation.command_type
    context = invocation.context
    make_event = invocation.make_event
    clock = invocation.clock
    id_gen = invocation.id_gen
    del events, command_type, context, clock, id_gen
    requested = _cleanup_requested_event(projection, payload.cleanup_id)
    if requested is None:
        return [
            command_rejected(
                make_event, "record_managed_snapshot_cleanup_applied", "unknown cleanup"
            )
        ]
    expected = {
        "snapshot_id": payload.snapshot_id,
        "snapshot_ref": payload.snapshot_ref,
        "tree_sha": payload.tree_sha,
        "commit_sha": payload.commit_sha,
        "node_id": payload.node_id,
        "lease_id": payload.lease_id,
        "lease_generation": payload.lease_generation,
        "snapshot_role": payload.snapshot_role,
    }
    request_data = requested.model_dump(mode="json")
    if any(request_data.get(key) != value for key, value in expected.items()):
        return [
            command_rejected(
                make_event,
                "record_managed_snapshot_cleanup_applied",
                "cleanup ownership conflicts",
            )
        ]
    if _cleanup_applied_exists(projection, payload.cleanup_id):
        return []
    return [
        make_event(
            "cleanup_applied",
            {
                "cleanup_id": payload.cleanup_id,
                "old_snapshot_id": payload.snapshot_id,
                "snapshot_ref": payload.snapshot_ref,
                "tree_sha": payload.tree_sha,
                "commit_sha": payload.commit_sha,
                "node_id": payload.node_id,
                "lease_id": payload.lease_id,
                "lease_generation": payload.lease_generation,
                "snapshot_role": payload.snapshot_role,
                "execution_id": request_data.get("execution_id"),
                "reason": request_data.get("reason"),
                "deleted_snapshot_ref": payload.deleted_snapshot_ref,
            },
        )
    ]
