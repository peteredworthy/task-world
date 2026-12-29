"""Outbox-to-agent bridge for graph runtime dispatch."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import secrets
import tempfile
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from sqlalchemy import func, select, text as sql_text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from pydantic import TypeAdapter, ValidationError

from orchestrator.artifacts import ArtifactIntegrityError, ArtifactNotFoundError, ArtifactStore
from orchestrator.config import (
    AgentId,
    program_digest,
    resolve_agent_id,
    AgentRunnerType,
    ChecklistStatus,
    ModelProfile,
)
from orchestrator.db import (
    AgentRunnerModelProfileDefaultModel,
    ConcurrencyConflictError,
    EventV2Model,
    RunRepository,
    SqliteEventStore,
    create_engine,
    create_session_factory,
    init_db,
    is_retriable_sqlite_write_conflict,
)
from orchestrator.git import (
    GitError,
    PreparedSnapshot,
    SnapshotIndexCache,
    SnapshotResult,
    WorktreeError,
    SnapshotPathLimitError,
    SnapshotSubmoduleUnsupportedError,
    ensure_snapshot_ref,
    open_git_objects,
    verify_snapshot_ref,
    restore_baseline_worktree,
    restore_paths,
    prepare_snapshot,
    publish_snapshot,
    snapshot_paths_metadata,
    worktree_tree_against_snapshot,
)
from orchestrator.graph import (
    program_inputs,
    integration_candidate,
    program_packet,
    program_verifier_inspections,
    program_assignment,
    BuilderCheckpointReason,
    Actor,
    ActorKind,
    clarification_decisions_for_task,
    node_attempts_view,
    authoritative_final_acceptance_snapshot,
    file_state_records_view,
    execution_attempts_view,
    task_unit_worker_candidate_view,
    task_region_snapshot_authority_view,
    latest_accepted_snapshot_id,
    final_audit_check_authority,
    execution_admission,
    input_bindings_for_node_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    node_states_view,
    requirements_for_node_view,
    routine_snapshot_dynamic_feature_view,
    project_node_max_attempts,
    output_record_payloads_view,
    CheckResultRecord,
    CheckCommandBindingError,
    BoundaryValidationError,
    DecisionContractResolutionError,
    RevisionEvidenceError,
    check_command_invocation,
    CandidateRecord,
    EventEnvelope,
    FileStatePolicy,
    CacheAuthorityPolicy,
    GraphCommandContext,
    GraphProjection,
    MAX_EVENT_ENVELOPE_BYTES,
    RunnerBoundaryEntry,
    PatchCommandContext,
    PatchEnvelope,
    SubmitPatchCommand,
    RequirementRecord,
    RecoveryPlanRecord,
    RecoveryPlanValue,
    ReliablePlanAssignmentCarrier,
    ReliablePlanModelAssignment,
    SemanticArtifactRecord,
    FileStateRecord,
    VerificationReportRecord,
    StoredArtifactRef,
    initial_projection,
    canonical_callback_payload_bytes,
    validate_check_command_binding,
    boundary_manifest_hash,
    cache_authority_binding,
    cache_authority_is_new_format,
    derive_cache_roots,
    first_authorized_cache_root,
    cache_authority_hash,
    run_state,
    thaw_json,
    safe_validation_diagnostics,
    safe_validation_path,
    semantic_schema_declarations_view,
    validate_semantic_artifact_content,
    effective_node_max_attempts,
    FakeClock,
    SequentialIdGenerator,
    WorktreeStatus,
    compile_decision,
    compile_implementation_plan,
    decision_answer_schema_for_node,
    decision_submission_schema_for_node,
    is_decision_family_name,
    decision_recovery_uses_legacy_contract,
    resolve_decision_context,
    resolve_decision_applicability,
    resolve_verification_decision_context,
    candidate_inspection_from_file_state,
)
from orchestrator.graph_runtime import prompts as _prompts
from orchestrator.graph_runtime.task_context import task_context_values_for_node
from orchestrator.state import Run
from orchestrator.graph_runtime.controller import (
    GraphCommandResult,
    GraphController,
    RuntimeBoundaryCapability,
    rebuild_projection,
)
from orchestrator.graph_runtime.crash_barrier import (
    CrashBarrier,
    CrashBarrierObservation,
    CrashBarrierPoint,
    CrashBarrierRecoveryProof,
    DisabledCrashBarrier,
)
from orchestrator.graph_runtime.candidate_inspection import (
    CandidateReads,
    read_large_candidate_entries,
)
from orchestrator.graph_runtime.check_execution import (
    CHECK_OUTPUT_EXTERNALIZE_BYTES as _CHECK_OUTPUT_EXTERNALIZE_BYTES,
    CHECK_OUTPUT_TAIL_CHARS as _CHECK_OUTPUT_TAIL_CHARS,
    CheckWorkspaceExecutionRequest,
    externalize_output,
    execute_check_workspace,
    settle_owned_check_workspace,
)
from orchestrator.graph_runtime.check_ownership import (
    CheckWorkspaceOwnership,
    check_ownership_id,
    require_check_process_settled,
)
from orchestrator.graph_runtime.data_command import (
    DataCommandError,
    data_command_baseline,
    execute_program_command,
)
from orchestrator.graph_runtime.completion import (
    CompletionContext,
    GraphCompletionCoordinator,
)
from orchestrator.graph_runtime.errors import (
    CacheScanBudgetExceededError,
    CompromisedFileStateError,
    FinalAuditSnapshotDriftError,
    FinalAuditSnapshotUnavailableError,
    FinalAuditSettlementError,
    InvalidExecutionContractError,
    ProcessQuiescenceError,
    RecoveryRestoreError,
    StaleProjectionError,
    SubmissionQualityGateError,
    WorktreeSettlementError,
    classify_failure,
)
from orchestrator.graph_runtime.retry_policy import (
    GraphWriteRetryDisposition,
    graph_write_retry_disposition,
)
from orchestrator.graph_runtime.file_state import (
    AcceptedTrees,
    FileStateBoundaryResult,
    HiddenChanges,
    WorktreeFileStateBaseline,
    capture_worktree_file_state_baseline,
    capture_file_state_boundary,
    collect_worktree_status,
)
from orchestrator.graph_runtime.gatekeeper import (
    ResidueClassifier,
    metadata_from_file_state_record,
    run_file_state_policy,
)
from orchestrator.graph_runtime.graph_mcp_registry import GraphMcpExecutionRegistry
from orchestrator.graph_runtime.outbox import (
    OutboxDeliveryDeferred,
    OutboxDispatcher,
    OutboxItem,
    SideEffectExecutor,
    agent_dispatch_outbox_item,
    runner_recovery_outbox_item,
)
from orchestrator.graph_runtime.process_observation import stop_reported_runner_process
from orchestrator.graph_runtime.runner_evidence import RunnerEvidenceRecorder
from orchestrator.graph_runtime.process_ownership import (
    ExecutionCancellation,
    GraphProcessRegistry,
    RunnerProcessIdentity,
    RunnerOwnedProcessRegistry,
    RunnerProcessOwner,
    join_tasks_through_cancellation,
    read_runner_process_identity,
)
from orchestrator.graph_runtime.snapshot_contents import (
    accepted_trees,
    hidden_changes,
    refuse_rejected_content,
    refuse_rejected_status,
)
from orchestrator.graph_runtime.snapshot_publication import SnapshotPublicationEffect
from orchestrator.graph_runtime.snapshot_cleanup import SnapshotCleanupEffect
from orchestrator.graph_runtime.runner_recovery import (
    RunnerRecoveryEffect,
    RunnerRecoveryRestorer,
)
from orchestrator.graph_runtime.rejection_evidence import (
    ReliablePlanRejectionRecorder,
    render_rejected_graph_patch_response,
    require_replayed_decision_receipt_before_retry,
    resolve_orchestrator_source_root,
)
from orchestrator.graph_runtime.store import GraphEventStore
from orchestrator.graph_runtime.gate_ownership import (
    GateOwnership,
    GateOwnershipEvidence,
    ensure_gate_process_group_gone,
    gate_workspace_from_evidence,
    latest_gate_ownership,
)
from orchestrator.graph_runtime.semantic_workspace_ownership import (
    SemanticWorkspaceOwnership,
    latest_semantic_workspace,
    latest_workspace_owner,
    latest_workspace_owners,
    semantic_workspace_paths,
    same_semantic_workspace_owner,
)
from orchestrator.graph_runtime.decision_submission import (
    DecisionSubmissionOrchestrator,
    submission_delivery_id,
    WorktreeBoundary,
)
from orchestrator.graph_runtime.general_submission import (
    ExecutionSubmissionCoordinator,
    GeneralSubmissionContext,
    GeneralSubmissionOrchestrator,
)
from orchestrator.graph_runtime.submission_gate import (
    ReadOnlyExecutionWorkspace,
    SubmissionGateBaseline,
    SubmissionGateCommandResult,
    capture_submission_gate_baseline,
    cleanup_read_only_execution_workspace,
    prepare_read_only_execution_workspace,
    resolve_submission_gate_applicability,
    resolve_submission_gate_commands_at_snapshot,
    submission_gate_failure_fingerprint,
)
from orchestrator.runners import (
    AgentConfigError,
    AgentNotFoundError,
    resolve_agent_binding,
    AgentRunner,
    ExecutionContext,
    ExecutionResult,
    RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    ReliablePlanToolPreflightError,
    build_dynamic_tool_specs,
    create_agent_runner,
    is_graph_capable_configuration,
    is_decision_submission,
    is_reliable_plan_planner,
    resolve_dispatch_tools,
    resolve_model_for_profile,
    SubmissionContract,
    SubmissionAcknowledgement,
    SubmissionOutputContract,
    SubmissionRejectionCategory,
    SubmissionRejectedError,
    SubmissionRepairExhaustedError,
    SubmissionInvocation,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionClosure,
    RunnerExecutionCloseRequest,
    is_advisory_submission,
    submission_rejection_requires_stop,
)
from orchestrator.graph_runtime.clarifications import request_graph_clarification
from orchestrator.graph_runtime.run_budget import read_execution_budget_state
from orchestrator.graph_runtime.errors import GraphExecutionBudgetExhaustedError
from orchestrator.workflow import (
    ClarificationQuestion,
    EventSignalTransport,
    GraphCheckWorkspaceObserved,
    SignalQueue,
    WorktreeMutationCoordinator,
)

MAX_GRAPH_PROMPT_CHARS = _prompts.MAX_GRAPH_PROMPT_CHARS
logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from orchestrator.workflow import GraphRunnerResourceSettlement

# Managed local-model executions may run for many minutes without a callback.
# This value is shared with the graph driver so the runner's asynchronous start
# heartbeat can never shorten the lease granted by the scheduling policy.
MANAGED_LEASE_TTL_SECONDS = 3600
MAX_GRAPH_JSON_SECTION_CHARS = _prompts.MAX_GRAPH_JSON_SECTION_CHARS
# Compatibility name retained for diagnostics/tests; all executable nodes now
# share this finite default through ``effective_node_max_attempts``.
DEFAULT_GAP_PLANNER_RUNTIME_DEATH_MAX_ATTEMPTS = 3
MAX_GRAPH_PROMPT_FIELD_CHARS = _prompts.MAX_GRAPH_PROMPT_FIELD_CHARS
DECISION_ANSWER_REJECTION_BUDGET = 2


def _requires_submission_quality_gate(context: GraphDispatchContext) -> bool:
    """Return whether this node owns mechanical snapshot acceptance."""
    return context.node_kind == "worker"


def _read_only_repository(context: GraphDispatchContext) -> bool:
    """Explicit read access for program operations and unit escalation."""
    return context.node_payload.get("access_mode") == "read_only" and (
        context.node_payload.get("program_operation") is not None
        or context.node_role == "escalation_planner"
    )


def _recovery_reason_for_finalization_error(
    error: Exception,
) -> Literal[
    "runner_died",
    "staged_artifact_missing",
    "staged_artifact_corrupt",
]:
    """Classify a staged-candidate failure without calling it a boundary mismatch."""
    if isinstance(error, ArtifactNotFoundError):
        return "staged_artifact_missing"
    if isinstance(error, ArtifactIntegrityError):
        return "staged_artifact_corrupt"
    return "runner_died"


async def _controller_ready_semantic_artifact_records(
    records: list[dict[str, object]],
    projection: GraphProjection,
    store: ArtifactStore,
) -> list[dict[str, object]]:
    """Resolve references before the callback envelope is content-addressed."""
    declarations = semantic_schema_declarations_view(projection)
    output: list[dict[str, object]] = []
    for raw_record in records:
        record = dict(raw_record)
        raw_value = record.get("value")
        if record.get("record_type") != "semantic_artifact" or not isinstance(raw_value, dict):
            output.append(record)
            continue
        value = dict(cast(dict[str, Any], raw_value))
        raw_ref = value.get("artifact_ref")
        if not isinstance(raw_ref, dict):
            output.append(record)
            continue
        ref = StoredArtifactRef.model_validate(raw_ref)
        content = await store.read(ref)
        decoded = json.loads(content.decode(ref.encoding or "utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("referenced semantic artifact JSON must contain an object")
        schema_id = value.get("schema_id")
        schema_version = value.get("schema_version")
        declaration = (
            declarations.get((schema_id, schema_version))
            if isinstance(schema_id, str)
            and isinstance(schema_version, int)
            and not isinstance(schema_version, bool)
            else None
        )
        if declaration is None:
            raise ValueError("referenced semantic artifact schema is undeclared")
        value["artifact_validation"] = {
            "declaration_record_id": declaration.record_id,
            "content_hash": ref.content_hash,
            "validated_json": decoded,
        }
        record["value"] = value
        output.append(record)
    return output


DEFAULT_CHECK_TIMEOUT_SECONDS = 300
MAX_STALE_COMMAND_RETRIES = 5
CHECK_OUTPUT_EXTERNALIZE_BYTES = _CHECK_OUTPUT_EXTERNALIZE_BYTES
CHECK_OUTPUT_TAIL_CHARS = _CHECK_OUTPUT_TAIL_CHARS


def _full_raw_patch_validation_diagnostics(
    payload: dict[str, Any],
    proposed_by_node_id: str,
) -> dict[str, Any] | None:
    """Return every safe raw-PatchOp error for the dynamic-tool response.

    Durable events retain the bounded form.  The Codex dynamic tool has a
    200-operation contract, so a normal tool invocation receives the complete
    safe accounting in-band; direct oversized commands are rejected at the
    command envelope before this preflight is reached.
    """

    raw_tool_input: object = getattr(payload, "tool_input", payload)
    tool_input = (
        cast(dict[str, Any], raw_tool_input) if isinstance(raw_tool_input, dict) else payload
    )
    nested = bool(getattr(payload, "nested", False))
    envelope_raw: object = tool_input.get("patch") if nested else tool_input

    if nested and not isinstance(envelope_raw, dict):
        diagnostics: list[dict[str, str]] = [
            {
                "path": "patch",
                "code": "model_type",
                "message": "Input must be an object",
            }
        ]
        diagnostics.extend(
            {
                "path": safe_validation_path((key,)),
                "code": "extra_forbidden",
                "message": "Extra field is not allowed",
            }
            for key in tool_input
            if key != "patch"
        )
        return _complete_validation_diagnostics(diagnostics)

    if not isinstance(envelope_raw, dict):
        return None
    envelope = cast(dict[str, Any], envelope_raw)
    prefix = "patch." if nested else ""
    raw_ops = envelope.get("ops")
    raw_ops_list = cast(list[object], raw_ops) if isinstance(raw_ops, list) else None
    if raw_ops_list is not None and len(raw_ops_list) > 200:
        return {
            "error_count": 1,
            "errors": [
                {
                    "path": f"{prefix}ops",
                    "code": "too_long",
                    "message": "At most 200 operations are allowed",
                }
            ],
            "omitted_error_count": 0,
        }
    diagnostics = []
    try:
        SubmitPatchCommand.model_validate(envelope)
    except ValidationError as exc:
        diagnostics.extend(_prefixed_validation_errors(exc, prefix))
    command_error_paths = {item["path"] for item in diagnostics}
    try:
        patch_envelope: dict[str, Any] = {
            "patch_id": envelope.get("patch_id"),
            "proposed_by_node_id": proposed_by_node_id,
            "base_graph_position": envelope.get("base_graph_position"),
            # Macro-only tool calls omit ``ops``; preserve that optional
            # transport shape as an empty operation list.  An explicitly
            # supplied null still reaches strict validation and is rejected.
            "ops": envelope["ops"] if "ops" in envelope else [],
            "rationale_record_id": envelope.get("rationale_record_id"),
        }
        PatchEnvelope.model_validate(patch_envelope)
    except ValidationError as exc:
        diagnostics.extend(
            item
            for item in _prefixed_validation_errors(exc, prefix)
            if item["path"] not in command_error_paths
        )
    if nested:
        diagnostics.extend(
            {
                "path": safe_validation_path((key,)),
                "code": "extra_forbidden",
                "message": "Extra field is not allowed",
            }
            for key in tool_input
            if key != "patch"
        )
    return _complete_validation_diagnostics(diagnostics)


def _prefixed_validation_errors(exc: ValidationError, prefix: str) -> list[dict[str, str]]:
    return [
        {**item, "path": f"{prefix}{item['path']}"}
        for item in safe_validation_diagnostics(exc, max_errors=None)["errors"]
    ]


def _complete_validation_diagnostics(
    diagnostics: list[dict[str, str]],
) -> dict[str, Any] | None:
    if not diagnostics:
        return None
    unique = {(item["path"], item["code"], item["message"]): item for item in diagnostics}
    errors = [unique[key] for key in sorted(unique, key=lambda item: (item[0], item[1], item[2]))]
    return {
        "error_count": len(errors),
        "errors": errors,
        "omitted_error_count": 0,
    }


_prompt_for_node = _prompts.prompt_for_node
_prompt_summary_for_node = _prompts.prompt_summary_for_node
_planner_evidence = _prompts.planner_evidence
_planner_packet = _prompts.planner_packet
_can_submit_graph_patch = _prompts.can_submit_graph_patch
_requires_graph_patch_before_submit = _prompts.requires_graph_patch_before_submit
_graph_patch_feedback_accepted = _prompts.graph_patch_feedback_accepted
_node_role = _prompts.node_role
_available_tools_for_context = _prompts.available_tools_for_context
_patch_payload_has_ops = _prompts.patch_payload_has_ops
_patch_payload_creates_successor_planner = _prompts.patch_payload_creates_successor_planner
_patch_payload_creates_finalization = _prompts.patch_payload_creates_finalization
_output_records_for_submit = _prompts.output_records_for_submit
_candidate_id_for_check = _prompts.candidate_id_for_check
_evaluated_record_citations = _prompts.evaluated_record_citations
_add_evaluated_record_citations = _prompts.add_evaluated_record_citations


def _declared_output_contract_error(
    context: GraphDispatchContext,
    records: list[dict[str, object]],
) -> str | None:
    """Preflight controller-owned and typed agent-authored output records."""
    contract = _submission_contract(context)
    if context.node_kind not in {"appeal", "oversight", "recovery"} and (
        contract is None or not contract.requires_arguments
    ):
        return None
    raw_outputs = context.node_payload.get("outputs")
    if not isinstance(raw_outputs, list):
        return None
    declared: dict[str, set[str]] = {}
    required_ports: set[str] = set()
    for raw_output in cast(list[object], raw_outputs):
        if not isinstance(raw_output, dict):
            continue
        output = cast(dict[str, object], raw_output)
        port = output.get("port")
        if not isinstance(port, str):
            continue
        schemas: set[str] = set()
        schema = output.get("schema")
        if isinstance(schema, str):
            schemas.add(schema)
        raw_schemas = output.get("schemas")
        if isinstance(raw_schemas, list):
            schemas.update(
                item for item in cast(list[object], raw_schemas) if isinstance(item, str)
            )
        declared[port] = schemas
        if output.get("required") is not False:
            required_ports.add(port)

    emitted_ports: set[str] = set()
    for index, record in enumerate(records):
        port = record.get("port")
        schema = record.get("schema")
        if not isinstance(port, str) or port not in declared:
            return (
                f"output contract preflight failed for node {context.node_id}: record {index} "
                f"uses unknown port {port}; declared ports={sorted(declared)}"
            )
        expected_schemas = declared[port]
        if expected_schemas and schema not in expected_schemas:
            return (
                f"output contract preflight failed for node {context.node_id}: record {index} "
                f"uses schema {schema} on {port}; expected schemas={sorted(expected_schemas)}"
            )
        emitted_ports.add(port)
    missing = sorted(required_ports - emitted_ports)
    if missing:
        return (
            f"output contract preflight failed for node {context.node_id}: "
            f"missing required ports={missing}"
        )
    return None


def _submission_contract(context: GraphDispatchContext) -> SubmissionContract | None:
    """Derive the runner-owned contract from accepted graph declarations."""
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None and is_decision_family_name(applicability.family):
        resolve_decision_context(context.graph_projection, context.node_id)
        schema_id, schema_version, _schema_sha256, schema = decision_answer_schema_for_node(
            context.graph_projection, context.node_id
        )
        schema = decision_submission_schema_for_node(context.graph_projection, context.node_id)
        outputs = [
            SubmissionOutputContract(
                port=applicability.output_port,
                schema_name=(
                    "SemanticArtifact"
                    if applicability.family == "implementation_plan"
                    else "DecisionAnswer"
                ),
                required=True,
                record_type=(
                    "semantic_artifact"
                    if applicability.family == "implementation_plan"
                    else "decision_answer"
                ),
                semantic_schema_id=schema_id,
                semantic_schema_version=schema_version,
                semantic_role=applicability.family,
                content_json_schema=schema,
            )
        ]
        if applicability.family == "work_result":
            # Candidate and file-state outputs are controller-owned. Only
            # concrete semantic-artifact siblings remain model-authored.
            raw_outputs = context.node_payload.get("outputs")
            if isinstance(raw_outputs, list):
                declarations = semantic_schema_declarations_view(context.graph_projection)
                for raw_output in cast(list[object], raw_outputs):
                    if not isinstance(raw_output, dict):
                        continue
                    output = cast(dict[str, object], raw_output)
                    port = output.get("port")
                    raw_schema = output.get("schema")
                    if (
                        not isinstance(port, str)
                        or port == applicability.output_port
                        or raw_schema != "SemanticArtifact"
                    ):
                        continue
                    raw_schema_id = context.node_payload.get("semantic_schema_id")
                    raw_schema_version = context.node_payload.get("semantic_schema_version")
                    if not isinstance(raw_schema_id, str) or not isinstance(
                        raw_schema_version, int
                    ):
                        raise ValueError(
                            f"node {context.node_id} output {port} has no semantic schema identity"
                        )
                    declaration = declarations.get((raw_schema_id, raw_schema_version))
                    if declaration is None:
                        raise ValueError(
                            f"node {context.node_id} output {port} references undeclared semantic "
                            f"schema {raw_schema_id}@{raw_schema_version}"
                        )
                    outputs.append(
                        SubmissionOutputContract(
                            port=port,
                            schema_name="SemanticArtifact",
                            required=output.get("required") is not False,
                            record_type="semantic_artifact",
                            semantic_schema_id=raw_schema_id,
                            semantic_schema_version=raw_schema_version,
                            semantic_role=declaration.value.semantic_role,
                            content_json_schema=cast(
                                dict[str, Any], thaw_json(declaration.value.json_schema)
                            ),
                        )
                    )
        return SubmissionContract(interaction_contract="decision-v1", outputs=tuple(outputs))
    if context.node_kind in {"appeal", "oversight", "recovery"}:
        raw_outputs = context.node_payload.get("outputs")
        if not isinstance(raw_outputs, list):
            return None
        for raw_output in cast(list[object], raw_outputs):
            if not isinstance(raw_output, dict):
                continue
            output = cast(dict[str, object], raw_output)
            if output.get("port") == "recovery_plan" and output.get("schema") == "RecoveryPlan":
                return SubmissionContract(
                    outputs=(
                        SubmissionOutputContract(
                            port="recovery_plan",
                            schema_name="RecoveryPlan",
                            required=output.get("required") is not False,
                            record_type="recovery_plan",
                            content_json_schema=RecoveryPlanValue.model_json_schema(),
                        ),
                    )
                )
        return None
    raw_outputs = context.node_payload.get("outputs")
    if not isinstance(raw_outputs, list):
        return None
    declarations = semantic_schema_declarations_view(context.graph_projection)
    outputs: list[SubmissionOutputContract] = []
    for raw_output in cast(list[object], raw_outputs):
        if not isinstance(raw_output, dict):
            continue
        output = cast(dict[str, object], raw_output)
        port = output.get("port")
        schema = output.get("schema")
        if not isinstance(port, str) or not isinstance(schema, str):
            continue
        schema_id = context.node_payload.get("semantic_schema_id")
        schema_version = context.node_payload.get("semantic_schema_version")
        declaration = None
        if (
            schema == "SemanticArtifact"
            and isinstance(schema_id, str)
            and isinstance(schema_version, int)
            and not isinstance(schema_version, bool)
        ):
            declaration = declarations.get((schema_id, schema_version))
            if declaration is None:
                raise ValueError(
                    f"node {context.node_id} output {port} references undeclared semantic "
                    f"schema {schema_id}@{schema_version}"
                )
        outputs.append(
            SubmissionOutputContract(
                port=port,
                schema_name=schema,
                required=output.get("required") is not False,
                record_type=("semantic_artifact" if schema == "SemanticArtifact" else None),
                semantic_schema_id=(schema_id if declaration is not None else None),
                semantic_schema_version=(schema_version if declaration is not None else None),
                semantic_role=(
                    declaration.value.semantic_role if declaration is not None else None
                ),
                content_json_schema=(
                    cast(dict[str, Any], thaw_json(declaration.value.json_schema))
                    if declaration is not None
                    else None
                ),
            )
        )
    return SubmissionContract(outputs=tuple(outputs)) if outputs else None


def _semantic_output_records_from_submit_args(
    context: GraphDispatchContext,
    args: dict[str, Any],
) -> list[dict[str, object]]:
    """Compose controller-owned records with model-authored semantic content."""
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    if applicability is not None and applicability.family == "implementation_plan":
        if set(args) != {"outputs"} or not isinstance(args.get("outputs"), dict):
            raise ValueError("decision discovery submit requires exactly the outputs object")
        outputs = cast(dict[str, Any], args["outputs"])
        if set(outputs) != {"semantic_artifact"} or not isinstance(
            outputs.get("semantic_artifact"), dict
        ):
            raise ValueError("decision discovery submit requires exactly outputs.semantic_artifact")
        compiled = compile_implementation_plan(
            context.graph_projection,
            node_id=context.node_id,
            execution_id=context.execution_id,
            answer=cast(dict[str, Any], outputs["semantic_artifact"]),
        )
        return [
            cast(
                dict[str, object],
                compiled.semantic_record.model_dump(mode="json", by_alias=True),
            )
        ]
    contract = _submission_contract(context)
    if contract is None or not contract.requires_arguments:
        if args:
            raise ValueError(f"node {context.node_id} submit does not accept output arguments")
        return _output_records_for_submit(context, [])
    unexpected = sorted(set(args) - {"outputs"})
    if unexpected:
        raise ValueError(
            f"node {context.node_id} submit has unknown fields={unexpected}; expected outputs"
        )
    raw_outputs = args.get("outputs")
    if not isinstance(raw_outputs, dict):
        raise ValueError(f"node {context.node_id} submit missing required object field outputs")
    authored = cast(dict[str, Any], raw_outputs)
    if is_advisory_submission(contract):
        if set(authored) != {"recovery_plan"}:
            raise ValueError(
                f"node {context.node_id} advisory submit requires exactly outputs.recovery_plan"
            )
        plan = RecoveryPlanValue.model_validate(authored["recovery_plan"])
        record = RecoveryPlanRecord.model_validate(
            {
                "record_id": f"recovery-plan-{context.execution_id}",
                "record_kind": "output",
                "record_type": "recovery_plan",
                "producer_node_id": context.node_id,
                "port": "recovery_plan",
                "schema": "RecoveryPlan",
                "value": plan.model_dump(mode="json"),
                "provenance": {
                    "source": "agent_submit",
                    "execution_id": context.execution_id,
                },
            }
        )
        return [cast(dict[str, object], record.model_dump(mode="json", by_alias=True))]
    if applicability is not None and applicability.family == "work_result":
        authored = {port: value for port, value in authored.items() if port != "decision"}
    declared_ports = {
        output.port
        for output in contract.outputs
        if output.content_json_schema
        and not (
            applicability is not None
            and applicability.family == "work_result"
            and output.port == "decision"
        )
    }
    unknown_ports = sorted(set(authored) - declared_ports)
    if unknown_ports:
        raise ValueError(
            f"node {context.node_id} submit has unknown output ports={unknown_ports}; "
            f"declared ports={sorted(declared_ports)}"
        )
    generated_records = [
        cast(dict[str, object], record) for record in _output_records_for_submit(context, [])
    ]
    generated_ports: set[str] = set()
    for record in generated_records:
        generated_port = record.get("port")
        if isinstance(generated_port, str):
            generated_ports.add(generated_port)
    ownership_collisions = sorted(generated_ports & declared_ports)
    if ownership_collisions:
        raise ValueError(
            f"node {context.node_id} output port {ownership_collisions[0]} has an ownership "
            "collision; the port is both controller-generated and agent-authored"
        )
    authored_records: list[dict[str, object]] = []
    for output in contract.outputs:
        if output.content_json_schema is None:
            continue
        if (
            applicability is not None
            and applicability.family == "work_result"
            and output.port == "decision"
        ):
            continue
        if output.port not in authored:
            if output.required:
                raise ValueError(
                    f"node {context.node_id} submit missing required output port {output.port}; "
                    f"expected schema={output.schema_name}, semantic identity="
                    f"{output.semantic_schema_id}@{output.semantic_schema_version}"
                )
            continue
        content = authored[output.port]
        if not isinstance(content, dict):
            raise ValueError(
                f"node {context.node_id} output port {output.port} expected "
                f"schema={output.schema_name}, semantic identity={output.semantic_schema_id}@"
                f"{output.semantic_schema_version}; content must be an object"
            )
        typed_content = cast(dict[str, Any], content)
        reserved_identity_fields = {
            "record_id",
            "record_kind",
            "record_type",
            "schema",
            "schema_version",
            "producer_node_id",
            "port",
            "semantic_schema_id",
            "semantic_schema_version",
            "semantic_role",
        }
        spoofed_fields = sorted(set(typed_content) & reserved_identity_fields)
        if spoofed_fields:
            raise ValueError(
                f"node {context.node_id} output port {output.port} expected "
                f"schema={output.schema_name}, semantic identity={output.semantic_schema_id}@"
                f"{output.semantic_schema_version}; trusted identity fields are not authorable: "
                f"{spoofed_fields}"
            )
        packet = (
            program_packet(context.graph_projection, context.node_id)
            if context.node_payload.get("program_operation")
            else None
        )
        record = SemanticArtifactRecord.model_validate(
            {
                "record_id": f"semantic-artifact-{context.execution_id}-{output.port}",
                "record_kind": "graph_record",
                "record_type": output.record_type,
                "schema_version": output.semantic_schema_version,
                "producer_node_id": context.node_id,
                "port": output.port,
                "schema": output.schema_name,
                "value": {
                    "semantic_role": output.semantic_role,
                    "schema_id": output.semantic_schema_id,
                    "schema_version": output.semantic_schema_version,
                    "content": dict(typed_content),
                    "provenance": {
                        "source": "agent_submit",
                        "execution_id": context.execution_id,
                    },
                    "source_record_ids": [s["record_id"] for s in packet["sources"].values()]
                    if packet
                    else [],
                    "requirement_ids": [
                        item
                        for item in cast(
                            list[Any], context.node_payload.get("bound_requirement_ids", [])
                        )
                        if isinstance(item, str)
                    ],
                    "task_region_id": str(
                        context.node_payload.get("task_region_id") or context.node_id
                    ),
                    "validation_status": "validated",
                    "authority_status": "accepted",
                },
            }
        )
        content_error = validate_semantic_artifact_content(
            record, semantic_schema_declarations_view(context.graph_projection)
        )
        if content_error is not None:
            raise ValueError(
                f"node {context.node_id} output port {output.port} expected "
                f"schema={output.schema_name}, semantic identity={output.semantic_schema_id}@"
                f"{output.semantic_schema_version}; content validation failed: {content_error}"
            )
        authored_records.append(
            cast(dict[str, object], record.model_dump(mode="json", by_alias=True))
        )

    controller_ports = {
        output.port for output in contract.outputs if output.content_json_schema is None
    }
    controller_records: list[dict[str, object]] = []
    for record in generated_records:
        port = record.get("port")
        if not isinstance(port, str):
            continue
        if port not in controller_ports:
            continue
        controller_records.append(record)
    return [*controller_records, *authored_records]


def _work_result_controller_records(
    context: GraphDispatchContext,
    *,
    answer: dict[str, Any],
    decision_request_id: str,
    snapshot_id: str,
    snapshot_ref: str | None,
    commit_sha: str | None,
    tree_sha: str,
    boundary_entries: list[RunnerBoundaryEntry] | tuple[RunnerBoundaryEntry, ...],
    runtime_file_state: FileStateRecord | None,
) -> list[dict[str, Any]]:
    """Rebuild runtime-owned worker records from durable snapshot facts."""
    compilation = compile_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id=decision_request_id,
        base_graph_position=context.graph_position,
        answer=answer["decision"],
    )
    records = [
        record.model_dump(mode="json", by_alias=True) for record in compilation.output_records
    ]
    records.extend(_semantic_output_records_from_submit_args(context, {"outputs": answer}))
    if answer["decision"].get("status") != "ready":
        return records
    candidate_records = _output_records_for_submit(context, [])
    for record in candidate_records:
        if record.get("record_type") == "candidate":
            value = record.get("value")
            if isinstance(value, dict):
                value["summary"] = answer["decision"]["summary"]
    records.extend(candidate_records)
    if runtime_file_state is not None:
        records.append(runtime_file_state.model_dump(mode="json", by_alias=True))
        return records
    # Older sealed envelopes did not carry classified inspection facts. Keep
    # their established minimal carrier; absence is never promoted to proof.
    records.append(
        {
            "record_id": f"file-state-{context.execution_id}",
            "record_kind": "file_state",
            "record_type": "file_state",
            "producer_node_id": context.node_id,
            "port": "file_state",
            "schema": "FileStateRecord",
            "snapshot_id": snapshot_id,
            "base_snapshot_id": context.base_snapshot_id,
            "verdict": "captured",
            "git": {
                "commit_sha": commit_sha,
                "tree_sha": tree_sha,
                "ref": snapshot_ref,
                "no_commit_reason": None,
            },
            "paths": [
                {"path": entry.path, "source": entry.kind, "status": entry.status}
                for entry in boundary_entries
                if entry.status != "tool_cache"
            ],
        }
    )
    return records


def _empty_event_list() -> list[EventEnvelope]:
    return []


def _empty_profile_defaults() -> dict[str, dict[str, str]]:
    return {}


def _empty_context_values() -> dict[str, str]:
    return {}


@dataclass(frozen=True)
class GraphDispatchContext:
    """Graph facts mapped into an existing runner execution context.

    Mapping decisions:
    - ``node_payload`` is the compiled executable node payload. It provides
      task title/context, role, candidate identity, tools, and verifier rubric.
    - ``requirements`` are reconstructed from requirement nodes bound to the
      executable node by compiler-created input bindings.
    - ``worktree_path`` is injected by runtime construction because filesystem
      location is run setup state, not a pure graph fact in slice 2.3.
    - Lease identity stays outside ``ExecutionContext`` and is copied into the
      graph callback envelope when the runner submits.
    """

    run_id: str
    node_id: str
    node_kind: str
    node_payload: dict[str, Any]
    requirements: list[str]
    worktree_path: str
    lease_id: str
    lease_generation: int
    execution_id: str
    base_snapshot_id: str
    dispatch_event_id: str
    dispatch_outbox_id: int | None = None
    dispatch_delivery_attempts: int | None = None
    dispatch_delivery_status: str | None = None
    cache_authority_hash: str = ""
    graph_projection: GraphProjection = field(default_factory=initial_projection)
    graph_events: list[EventEnvelope] = field(default_factory=_empty_event_list)
    graph_position: int = 0
    node_role: str = ""
    runtime_task_id: str | None = None
    clarification_decisions: tuple[dict[str, str], ...] = ()
    agent_system_prompt: str | None = None
    effective_profile: ModelProfile | None = None
    model_profile_defaults: dict[str, dict[str, str]] = field(
        default_factory=_empty_profile_defaults
    )
    # The task's referenced `context_from` texts, keyed by placeholder
    # (`intent` and `context.intent`); read from the worktree at dispatch.
    task_context_values: dict[str, str] = field(default_factory=_empty_context_values)
    # Immutable final prompt/contract/tool inputs prepared before any model
    # start reservation or physical worktree baseline. Runtime callbacks are
    # installed only on the fresh per-execution object decoded from this value.
    prepared_execution_json: str | None = None
    prepared_prompt_summary_json: str | None = None
    # Resolved from the durable gate baseline only after worktree preparation.
    host_validation_command: str | None = None
    # A verifier can inspect large files only on this exact isolated tree.
    candidate_reads: CandidateReads | None = None

    def __post_init__(self) -> None:
        """Keep direct legacy contexts truthful while production supplies the head."""
        if self.graph_position == 0 and self.graph_events:
            object.__setattr__(
                self,
                "graph_position",
                max(event.position for event in self.graph_events),
            )


def _crash_barrier_observation(
    context: GraphDispatchContext,
    *,
    point: CrashBarrierPoint,
    attempt_state: Literal[
        "baseline_captured",
        "submission_staged",
        "completion_witnessed",
        "finalized",
    ],
) -> CrashBarrierObservation:
    """Project only canonical facts needed by the operator crash drill."""
    recovered_attempts = sorted(
        (
            attempt
            for attempt in execution_attempts_view(context.graph_projection).values()
            if attempt.node_id == context.node_id
            and attempt.lease_generation < context.lease_generation
            and attempt.state == "recovered"
            and attempt.completion_disposition == "restored_unwitnessed"
            and attempt.retry_scheduled
        ),
        key=lambda attempt: attempt.lease_generation,
        reverse=True,
    )[:20]
    recovered_proofs = [
        CrashBarrierRecoveryProof(
            node_id=attempt.node_id,
            execution_id=attempt.execution_id,
            lease_generation=attempt.lease_generation,
            state="recovered",
            completion_disposition="restored_unwitnessed",
            retry_authorized=True,
        )
        for attempt in recovered_attempts
    ]
    semantic_stage = context.node_payload.get("semantic_stage")
    return CrashBarrierObservation(
        run_id=context.run_id,
        node_id=context.node_id,
        execution_id=context.execution_id,
        lease_id=context.lease_id,
        lease_generation=context.lease_generation,
        node_kind=context.node_kind,
        node_role=context.node_role or "unknown",
        semantic_stage=semantic_stage if isinstance(semantic_stage, str) else "unknown",
        point=point,
        attempt_state=attempt_state,
        recovered_attempts=tuple(recovered_proofs),
    )


MAX_BUILDER_REPORT_CHARS = 2_000


def _builder_return_report(result: ExecutionResult) -> str:
    """Return the builder's closing output for the next execution."""
    text = "\n".join(line for line in result.output_lines if line.strip()).strip()
    if not text:
        return "The builder ended without submitting and left no final message."
    return text[-MAX_BUILDER_REPORT_CHARS:]


def _runner_close_observation_matches(
    execution_id: str,
    close_request_id: str | None,
    delivery: RunnerExecutionCloseDelivery | None,
    result: ExecutionResult,
) -> bool:
    """Require the completed runner result to bind to this staged close request."""
    return (
        close_request_id is not None
        and delivery is not None
        and delivery.execution_id == execution_id
        and delivery.close_request_id == close_request_id
        and result.completion_close_request_id == close_request_id
    )


async def assemble_graph_dispatch_context(
    session_factory: async_sessionmaker[AsyncSession],
    item: OutboxItem,
    *,
    worktree_path: str,
) -> GraphDispatchContext:
    """Assemble the production dispatch context from durable graph facts."""

    payload = item.payload
    node_id = str(payload["node_id"])
    async with session_factory() as session:
        store = GraphEventStore(session)
        projection, events, graph_position = await store.load_projection_with_tail(item.run_id)

        node_payload = _node_payload(events, node_id, projection=projection)
        node_kind = str(node_payload.get("kind", "worker"))
        agent_id = _graph_agent_id(node_kind, node_payload)
        task_profile = node_payload.get("profile")
        agent_binding = (
            await resolve_agent_binding(
                session, agent_id, ModelProfile(task_profile) if task_profile is not None else None
            )
            if agent_id is not None
            else None
        )
        # The binding still chooses an escalation planner's model profile, but
        # the Builder's system prompt ("implement the requirements…") would
        # contradict its brief, which is to decide a task unit's next step.
        agent_system_prompt = (
            agent_binding.agent.system_prompt
            if agent_binding and node_payload.get("role") != "escalation_planner"
            else None
        )
        effective_profile = agent_binding.effective_profile if agent_binding else None
        model_profile_defaults: dict[str, dict[str, str]] = {}
        defaults = await session.scalars(select(AgentRunnerModelProfileDefaultModel))
        for default in defaults:
            model_profile_defaults.setdefault(default.runner_type, {})[default.profile] = (
                default.model
            )
        config_task_id = node_payload.get("task_id")
        frozen = program_assignment(projection, agent_id) if agent_id else None
        if frozen is not None:
            if not agent_binding or (
                frozen["profile"] != agent_binding.effective_profile.value
                or frozen["prompt_digest"] != program_digest(agent_binding.agent.system_prompt)
            ):
                raise InvalidExecutionContractError(
                    "agent instructions or profile changed since launch"
                )
            model_profile_defaults = {
                runner: {frozen["profile"]: frozen["model"]} if frozen["model"] else {}
                for runner in (t.value for t in AgentRunnerType)
            }
        owner_step_id = node_payload.get("step_id")
        runtime_task_id = config_task_id if isinstance(config_task_id, str) else None
        clarification_decisions = (
            clarification_decisions_for_task(projection, runtime_task_id, step_id=owner_step_id)
            if runtime_task_id is not None
            else ()
        )

    _guard_no_pending_compromised_file_state_bindings(projection, node_id)
    binding = cache_authority_binding(projection)
    lease = leases_view(projection).get(str(payload["lease_id"]))
    dispatch_hash = payload.get("cache_authority_hash")
    node_hash = node_payload.get("cache_authority_hash")
    lease_hash = lease.cache_authority_hash if lease is not None else None
    if cache_authority_is_new_format(projection) and (
        not isinstance(dispatch_hash, str)
        or not isinstance(node_hash, str)
        or not isinstance(lease_hash, str)
    ):
        raise ValueError(
            "new-format dispatch requires cache authority hashes on dispatch, lease, and node"
        )
    if any(
        value is not None and value != binding.hash
        for value in (dispatch_hash, lease_hash, node_hash)
    ):
        raise ValueError(
            "cache authority mismatch between dispatch, lease, node, and routine snapshot"
        )
    base_snapshot_id = payload.get("base_snapshot_id")
    if not isinstance(base_snapshot_id, str) or not base_snapshot_id:
        raise ValueError("agent dispatch payload missing base_snapshot_id")
    node_role = _node_role(node_kind, node_payload)

    async def read_run() -> Run:
        async with session_factory() as session:
            return await RunRepository(session).get(item.run_id)

    return GraphDispatchContext(
        run_id=item.run_id,
        node_id=node_id,
        node_kind=node_kind,
        node_role=node_role,
        node_payload=node_payload,
        requirements=_requirements_for_node(projection, node_id, events),
        worktree_path=worktree_path,
        lease_id=str(payload["lease_id"]),
        lease_generation=_payload_int(payload, "generation"),
        execution_id=str(payload["execution_id"]),
        base_snapshot_id=base_snapshot_id,
        dispatch_event_id=item.event_id,
        dispatch_outbox_id=item.outbox_id,
        dispatch_delivery_attempts=item.attempts,
        dispatch_delivery_status=item.status,
        cache_authority_hash=binding.hash,
        graph_projection=projection,
        graph_events=list(events),
        graph_position=graph_position,
        runtime_task_id=runtime_task_id,
        clarification_decisions=clarification_decisions,
        agent_system_prompt=agent_system_prompt,
        effective_profile=effective_profile,
        model_profile_defaults=model_profile_defaults,
        task_context_values=await task_context_values_for_node(
            projection, node_id, node_role, node_payload, worktree_path, read_run=read_run
        ),
    )


def _graph_agent_id(node_kind: str, node_payload: dict[str, Any]) -> str | None:
    """Resolve a durable graph binding with stable factory role IDs."""
    if node_kind == "verifier":
        field = "verifier_agent"
        phase = "verifier"
    elif node_kind == "planner":
        field = "builder_agent"
        phase = "planner"
    elif node_kind in {"worker", "summarizer", "appeal", "oversight", "recovery"}:
        field = "builder_agent"
        phase = "builder"
    else:
        return None
    configured = node_payload.get(field)
    if configured is None:
        return resolve_agent_id(phase)
    try:
        return TypeAdapter[str](AgentId).validate_python(configured)
    except ValidationError as exc:
        raise AgentConfigError("graph", f"{field} must be a valid stable Agent ID: {exc}") from exc


@dataclass(frozen=True)
class RunnerBoundaryCapture:
    """One durable snapshot plus the typed manifest for its filesystem boundary."""

    snapshot: PreparedSnapshot
    entries: list[dict[str, str]]
    boundary_hash: str
    cache_roots: list[dict[str, str] | str]
    cache_status_evidence: list[dict[str, str]]
    hidden: HiddenChanges = HiddenChanges()


class GraphAgentFactory(Protocol):
    def preflight(
        self,
        context: GraphDispatchContext,
        execution_context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None: ...

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner: ...


@dataclass
class _AgentExecutionSession:
    """Execution-local callback state for one ``_run_agent`` invocation.

    The dispatch executor still owns the task, runner process, submission, and
    finalization protocols.  This object deliberately owns only mutable facts
    that a runner-facing callback may observe or change.  It is never retained
    by the executor after the execution closes.
    """

    context: GraphDispatchContext
    runner: AgentRunner
    managed: bool
    execution_task: asyncio.Task[Any] | None
    request_clarification: Callable[[GraphDispatchContext, AgentRunner, str], Awaitable[str]]
    on_agent_output: Callable[[GraphDispatchContext, list[str]], Awaitable[None]] | None
    admission_check: (
        Callable[[Literal["graph_patch", "grade", "clarification"]], Awaitable[None]] | None
    ) = None
    submit_handler: (
        Callable[
            [dict[str, Any] | SubmissionInvocation | None], Awaitable[SubmissionAcknowledgement]
        ]
        | None
    ) = None
    submit_graph_patch_handler: Callable[[dict[str, Any]], Awaitable[str]] | None = None
    rejection_limit_reached: Callable[[GraphDispatchContext], Awaitable[bool]] | None = None
    grades: list[tuple[str, str, str | None]] = field(default_factory=lambda: [])
    graph_patch_submitted: bool = False
    graph_patch_accepted: bool = False
    graph_successor_accepted: bool = False
    graph_finalization_accepted: bool = False
    submitted_callback: bool = False
    submission_acknowledgement: SubmissionAcknowledgement | None = None
    first_submission_rejection_category: SubmissionRejectionCategory | None = None
    first_submission_rejection_detail: str | None = None
    submission_rejection_categories: set[SubmissionRejectionCategory] = field(
        default_factory=lambda: set()
    )
    latest_submission_rejection: SubmissionAcknowledgement | None = None
    decision_answer_budget_exhausted: bool = False
    close_delivery: RunnerExecutionCloseDelivery | None = None
    planner_rejection_limit_exhausted: bool = False
    reports_tool_response_delivery: bool = False
    clarification_requested: asyncio.Event = field(default_factory=asyncio.Event)
    file_state_rejected: bool = False
    graph_mcp_session_id: str | None = None
    transport_channel: str = "in_process"
    _direct_submission_sequence: int = 0
    _closed: bool = False

    def ensure_open(self) -> None:
        """Reject delayed runner callbacks once their execution has exited."""
        if self._closed:
            raise ValueError("execution callback rejected after execution closed")

    def close(self) -> None:
        """Reject any later callback, including calls already in transport."""
        self._closed = True

    def next_submission_invocation(self, arguments: dict[str, Any] | None) -> SubmissionInvocation:
        """Build a fallback identity when direct ingress has no trusted request ID.

        Each direct call is a distinct request, even when its arguments are
        unchanged after the runner repairs files. Transport adapters supply
        their own stable request IDs for genuine redelivery.
        """
        self.ensure_open()
        try:
            payload_bytes = canonical_callback_payload_bytes(arguments)
        except BoundaryValidationError:
            # Invalid/oversized direct calls still need to reach coordinator
            # policy, which returns a bounded transport rejection. This
            # deterministic fallback is only an in-process idempotency hint.
            payload_bytes = repr(arguments).encode("utf-8", errors="replace")
        self._direct_submission_sequence += 1
        request_id = hashlib.sha256(
            payload_bytes + b"\x00" + str(self._direct_submission_sequence).encode("ascii")
        ).hexdigest()
        transport_session_id = self.graph_mcp_session_id or (
            f"{self.context.run_id}:{self.context.execution_id}"
        )
        attempt_id = (
            "answer-attempt-"
            + hashlib.sha256(
                "\x00".join(
                    (
                        self.context.execution_id,
                        transport_session_id,
                        request_id,
                    )
                ).encode("utf-8")
            ).hexdigest()[:24]
        )
        return SubmissionInvocation(
            execution_id=self.context.execution_id,
            answer_attempt_id=attempt_id,
            transport_channel=self.transport_channel,
            transport_session_id=transport_session_id,
            transport_request_id=request_id,
            arguments=arguments,
        )

    async def on_checklist_update(
        self,
        _req_id: str,
        _status: ChecklistStatus,
        _note: str | None,
    ) -> None:
        """Compatibility no-op: checklist status is advisory runner telemetry only."""
        self.ensure_open()

    async def stop_runner_after_noncorrectable_rejection(
        self,
        acknowledgement: SubmissionAcknowledgement,
    ) -> None:
        self.ensure_open()
        if not submission_rejection_requires_stop(acknowledgement):
            return
        stop = getattr(self.runner, "request_submission_rejection_stop", None)
        if not callable(stop):
            return
        stop_result = stop()
        if not inspect.isawaitable(stop_result):
            raise ValueError("runner rejection-stop hook is not awaitable")
        await cast(Awaitable[object], stop_result)

    async def on_request_clarification(self, question: str) -> str:
        self.ensure_open()
        if self.admission_check is not None:
            await self.admission_check("clarification")
        receipt = await self.request_clarification(self.context, self.runner, question)
        self.clarification_requested.set()
        return receipt

    async def on_submit(
        self,
        submit_args: dict[str, Any] | SubmissionInvocation | None = None,
    ) -> SubmissionAcknowledgement:
        # A managed runner can redeliver a previously staged callback after
        # reconnect.  Its handler re-reads the canonical acknowledgement; do
        # not turn that idempotent readback into a synthetic late-callback
        # rejection.  Direct/test executions have no durable attempt and must
        # reject after their owner exits.
        if self._closed and not self.managed:
            self.ensure_open()
        if self.submit_handler is None:
            raise ValueError("execution submission callback is not configured")
        if self.managed and not isinstance(submit_args, SubmissionInvocation):
            submit_args = self.next_submission_invocation(submit_args)
        return await self.submit_handler(submit_args)

    async def on_submit_graph_patch(self, patch_payload: dict[str, Any]) -> str:
        self.ensure_open()
        if self.submit_graph_patch_handler is None:
            raise ValueError("graph patch callback is not configured")
        if self.submitted_callback:
            raise ValueError("submission is already staged; graph patch is not permitted")
        if self.admission_check is not None:
            await self.admission_check("graph_patch")
        self.graph_patch_submitted = True
        feedback = await self.submit_graph_patch_handler(patch_payload)
        if _graph_patch_feedback_accepted(feedback):
            self.graph_patch_accepted = True
            if _patch_payload_creates_successor_planner(patch_payload):
                self.graph_successor_accepted = True
            if _patch_payload_creates_finalization(patch_payload):
                self.graph_finalization_accepted = True
            patch_has_ops = _patch_payload_has_ops(patch_payload)
            if self.context.node_role == "gap_planner":
                self.context.node_payload["_accepted_gap_planner_patch_had_ops"] = patch_has_ops
            if patch_has_ops:
                self.context.node_payload["_accepted_graph_patch_had_ops"] = True
        elif self.rejection_limit_reached is not None and await self.rejection_limit_reached(
            self.context
        ):
            self.planner_rejection_limit_exhausted = True
            if not self.reports_tool_response_delivery:
                self.on_tool_response_sent()
        return feedback

    def on_tool_response_sent(self) -> None:
        # Recording a tool receipt can suspend before the adapter writes the
        # response. Stop only after the exhausted planner receives its answer.
        if self.planner_rejection_limit_exhausted and self.execution_task is not None:
            asyncio.get_running_loop().call_soon(self.execution_task.cancel)

    async def on_grade(self, req_id: str, grade: str, grade_reason: str | None) -> None:
        self.ensure_open()
        if self.admission_check is not None:
            await self.admission_check("grade")
        self.grades.append((req_id, grade, grade_reason))

    async def on_output(self, lines: list[str]) -> None:
        """Forward diagnostic output; this callback does not author graph state."""
        self.ensure_open()
        if self.on_agent_output is not None:
            await self.on_agent_output(self.context, lines)


class GraphToolCatalogProvider(Protocol):
    """Validates the selected runner's concrete reliable-plan definitions."""

    def preflight(
        self,
        context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None: ...


class GraphRunnerBuilder(Protocol):
    """Injectable selected-runner construction boundary."""

    def __call__(
        self,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner: ...


class SelectedRunnerGraphToolCatalog:
    """Production catalog backed by the concrete selected-runner adapters."""

    def __init__(
        self,
        runner_type: AgentRunnerType,
        runner_config: Mapping[str, Any],
    ) -> None:
        self._runner_type = runner_type
        self._runner_config = dict(runner_config)

    def preflight(
        self,
        context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None:
        if self._runner_type == AgentRunnerType.CODEX_SERVER:
            # This is the same concrete definition builder passed to
            # ``thread/start.dynamicTools`` by CodexServerAgent.execute().
            build_dynamic_tool_specs(context=context)
            return

        if self._runner_type == AgentRunnerType.CLI_SUBPROCESS:
            command = str(self._runner_config.get("command", "claude"))
            if not is_graph_capable_configuration(self._runner_type, self._runner_config):
                self._reject_delivery(
                    "CLI subprocess command "
                    f"{command!r} cannot attach the per-execution graph MCP server; "
                    "select a graph-capable runner configuration for reliable-plan execution"
                )
            if not graph_mcp_available:
                self._reject_delivery(
                    f"the per-execution graph MCP registry is unavailable for CLI command {command!r}"
                )

            # Build the actual FastMCP server used by the scheduled execution.
            # Its registration path constructs and validates the concrete JSON
            # schemas, so a missing or malformed registration is rejected here.
            from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server

            async def receive_patch(_payload: dict[str, Any]) -> str:
                return "preflight-only"

            build_graph_mcp_server(
                receive_patch,
                None,
                allowed_tools=context.available_tools,
                required_tools=context.required_tools,
            )
            return

        if self._runner_type == AgentRunnerType.OPENHANDS_LOCAL:
            if not graph_mcp_available:
                self._reject_delivery(
                    "the per-execution graph MCP registry is unavailable for OpenHands local"
                )

            from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server

            async def receive_patch(_payload: dict[str, Any]) -> str:
                return "preflight-only"

            build_graph_mcp_server(
                receive_patch,
                None,
                allowed_tools=context.available_tools,
                required_tools=context.required_tools,
            )
            return

        self._reject_delivery(
            f"runner {self._runner_type.value!r} has no reliable-plan graph tool adapter"
        )

    @staticmethod
    def _reject_delivery(reason: str) -> None:
        raise ReliablePlanToolPreflightError(
            invalid_tools={name: reason for name in RELIABLE_PLAN_REQUIRED_TOOL_NAMES}
        )


class StaticGraphAgentFactory:
    """Production-oriented adapter around the existing runner registry."""

    def __init__(
        self,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        *,
        graph_tool_catalog: GraphToolCatalogProvider | None = None,
        runner_builder: GraphRunnerBuilder = create_agent_runner,
    ) -> None:
        self._runner_type = runner_type
        self._runner_config = dict(runner_config or {})
        self._graph_tool_catalog = graph_tool_catalog or SelectedRunnerGraphToolCatalog(
            runner_type,
            self._runner_config,
        )
        self._runner_builder = runner_builder

    def preflight(
        self,
        context: GraphDispatchContext,
        execution_context: ExecutionContext,
        *,
        graph_mcp_available: bool,
    ) -> None:
        self._graph_tool_catalog.preflight(
            execution_context,
            graph_mcp_available=graph_mcp_available,
        )
        self._validated_reliable_plan_assignment(context)

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        phase = "verifying" if context.node_kind == "verifier" else "building"
        runner_config = dict(self._runner_config)
        assignment = self._validated_reliable_plan_assignment(context)
        if assignment is not None:
            runner_config["model"] = assignment.model
        else:
            model = resolve_model_for_profile(
                context.effective_profile,
                context.model_profile_defaults.get(self._runner_type.value, {}),
                runner_config.get("model"),
            )
            if model is not None:
                runner_config["model"] = model
        return self._runner_builder(
            self._runner_type,
            runner_config,
            run_id=context.run_id,
            phase=phase,
        )

    def _validated_reliable_plan_assignment(
        self, context: GraphDispatchContext
    ) -> ReliablePlanModelAssignment | None:
        payload = context.node_payload
        root_payload = node_payload_view(context.graph_projection, "root") or {}
        raw_authoritative_carrier = root_payload.get("reliable_plan_assignment_carrier")
        reliable_plan_membership = isinstance(
            root_payload.get("reliable_plan_skeleton_id"), str
        ) or any(
            isinstance(
                (node_payload_view(context.graph_projection, node_id) or {}).get(
                    "reliable_plan_skeleton_id"
                ),
                str,
            )
            for node_id in node_kinds_view(context.graph_projection)
        )
        if not reliable_plan_membership:
            return None
        if not isinstance(raw_authoritative_carrier, dict):
            raise InvalidExecutionContractError(
                "reliable-plan graph is missing root sealed assignment carrier; "
                "historical runs remain readable but cannot execute"
            )
        try:
            authoritative_carrier = ReliablePlanAssignmentCarrier.model_validate(
                raw_authoritative_carrier
            )
        except ValueError as exc:
            raise InvalidExecutionContractError(
                "reliable-plan root sealed assignment carrier is invalid"
            ) from exc
        raw_carrier = payload.get("reliable_plan_assignment_carrier")
        if not isinstance(raw_carrier, dict):
            raise InvalidExecutionContractError(
                "reliable-plan execution is missing sealed assignment carrier; "
                "recreate the run with a qualified assignment arm"
            )
        try:
            carrier = ReliablePlanAssignmentCarrier.model_validate(raw_carrier)
        except ValueError as exc:
            raise InvalidExecutionContractError(
                "reliable-plan node sealed assignment carrier is invalid"
            ) from exc
        if carrier != authoritative_carrier:
            raise InvalidExecutionContractError(
                "reliable-plan node assignment carrier does not match root authority"
            )
        if carrier.selected_runner_type != self._runner_type.value:
            raise InvalidExecutionContractError(
                "reliable-plan selected runner mismatch: "
                f"node requires {carrier.selected_runner_type}, dispatch selected "
                f"{self._runner_type.value}"
            )
        raw_role = payload.get("reliable_plan_assignment_role")
        if not isinstance(raw_role, str) or raw_role not in {
            "planner",
            "discovery_worker",
            "implementation_worker",
            "correction_worker",
            "verifier",
            "successor_planner",
        }:
            raise InvalidExecutionContractError("reliable-plan node has invalid assignment role")
        expected_role = self._reliable_plan_role_for_payload(payload)
        if raw_role != expected_role:
            raise InvalidExecutionContractError(
                "reliable-plan node assignment role does not match controller-derived role"
            )
        assignment = carrier.assignment_for(cast(Any, raw_role))
        if payload.get("reliable_plan_selected_runner_type") != carrier.selected_runner_type:
            raise InvalidExecutionContractError(
                "reliable-plan node selected-runner stamp does not match carrier"
            )
        if payload.get("runner_model_override") != assignment.model:
            raise InvalidExecutionContractError(
                "reliable-plan node model stamp does not match carrier"
            )
        if payload.get("profile") != assignment.profile.value:
            raise InvalidExecutionContractError(
                "reliable-plan node profile stamp does not match carrier"
            )
        return assignment

    @staticmethod
    def _reliable_plan_role_for_payload(payload: dict[str, Any]) -> str:
        kind = payload.get("kind")
        stage = payload.get("semantic_stage")
        role = payload.get("role")
        if kind == "verifier":
            return "verifier"
        if kind == "planner":
            if stage == "successor_planning" or role == "gap_planner":
                return "successor_planner"
            return "planner"
        if kind == "worker":
            if stage == "discovery":
                return "discovery_worker"
            if stage == "corrective_work" or role in {
                "correction_worker",
                "corrective_worker",
            }:
                return "correction_worker"
            if stage == "effectful_batch" or payload.get("access_mode") == "write":
                return "implementation_worker"
        raise InvalidExecutionContractError(
            "reliable-plan model-backed node has ambiguous assignment role"
        )


def _runtime_death_max_attempts(context: GraphDispatchContext) -> int | None:
    return effective_node_max_attempts(
        context.node_kind,
        context.node_payload.get("max_attempts"),
    )


def _reliable_plan_rejection_limit(context: GraphDispatchContext) -> int | None:
    if not is_reliable_plan_planner(node_kind=context.node_kind, node_payload=context.node_payload):
        return None
    dynamic_feature = routine_snapshot_dynamic_feature_view(context.graph_projection) or {}
    value = dynamic_feature.get("max_rejected_plan_proposals_per_planner")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _authority_file_state_policy(context: GraphDispatchContext) -> FileStatePolicy:
    """Runtime boundary authority comes exclusively from the verified snapshot."""
    binding = cache_authority_binding(context.graph_projection)
    if context.cache_authority_hash and binding.hash != context.cache_authority_hash:
        raise ValueError("dispatch cache authority binding changed before worktree access")
    return run_file_state_policy(context.graph_projection)


def _authority_cache_policy(context: GraphDispatchContext) -> CacheAuthorityPolicy:
    binding = cache_authority_binding(context.graph_projection)
    if context.cache_authority_hash and binding.hash != context.cache_authority_hash:
        raise ValueError("dispatch cache authority binding changed before worktree access")
    return binding.policy


class StagedPayloadResolver(Protocol):
    async def __call__(
        self, run_id: str, execution_id: str, *, worktree_lock_held: bool
    ) -> dict[str, Any]: ...


class SubmissionGateFailurePersister(Protocol):
    async def __call__(
        self,
        context: GraphDispatchContext,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> str: ...


class SubmissionGateAuditPersister(Protocol):
    async def __call__(
        self,
        context: GraphDispatchContext,
        *,
        phase: str,
        base_tree_sha: str,
        candidate_tree_sha: str | None,
        status: str,
        failure_fingerprint: str | None,
        report: dict[str, Any],
    ) -> str: ...


class SubmissionCommandHandler(Protocol):
    async def __call__(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object],
        *,
        preserve_observed_graph_position: bool = False,
    ) -> GraphCommandResult: ...


class _DecisionSubmissionRuntimeAdapter:
    """Narrow decision-submission port backed by the dispatch infrastructure."""

    def __init__(
        self,
        *,
        worktree_execution_lock: asyncio.Lock,
        file_state_baselines: Mapping[str, WorktreeFileStateBaseline],
        snapshot_indexes: SnapshotIndexCache,
        controller: GraphController,
        artifact_store: ArtifactStore,
        session_factory: async_sessionmaker[AsyncSession],
        crash_barrier: CrashBarrier,
        read_acknowledgement: Callable[
            [GraphDispatchContext], Awaitable[SubmissionAcknowledgement | None]
        ],
        resolve_staged_payload: StagedPayloadResolver,
        worktree_boundary: WorktreeBoundary,
        load_gate_baseline: Callable[[GraphDispatchContext], Awaitable[SubmissionGateBaseline]],
        persist_gate_failure: SubmissionGateFailurePersister,
        persist_gate_audit: SubmissionGateAuditPersister,
        gate_ownership: Callable[..., GateOwnership],
        command_handler: SubmissionCommandHandler,
        position_reader: Callable[[str], Awaitable[int]],
    ) -> None:
        self.worktree_execution_lock = worktree_execution_lock
        self.file_state_baselines = file_state_baselines
        self._snapshot_indexes = snapshot_indexes
        self.controller = controller
        self.artifact_store = artifact_store
        self.session_factory = session_factory
        self.crash_barrier = crash_barrier
        self._read_acknowledgement = read_acknowledgement
        self._resolve_staged_payload = resolve_staged_payload
        self._worktree_boundary = worktree_boundary
        self._load_gate_baseline = load_gate_baseline
        self._persist_gate_failure = persist_gate_failure
        self._persist_gate_audit = persist_gate_audit
        self._gate_ownership = gate_ownership
        self._command_handler = command_handler
        self._position_reader = position_reader

    async def read_submission_acknowledgement(
        self, context: GraphDispatchContext
    ) -> SubmissionAcknowledgement | None:
        return await self._read_acknowledgement(context)

    async def resolve_staged_callback_payload(
        self, run_id: str, execution_id: str, *, worktree_lock_held: bool
    ) -> dict[str, Any]:
        return await self._resolve_staged_payload(
            run_id, execution_id, worktree_lock_held=worktree_lock_held
        )

    @property
    def run_worktree_boundary(self) -> WorktreeBoundary:
        return self._worktree_boundary

    async def load_submission_gate_baseline(
        self, context: GraphDispatchContext
    ) -> SubmissionGateBaseline:
        return await self._load_gate_baseline(context)

    async def persist_submission_gate_failure(
        self,
        context: GraphDispatchContext,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> str | None:
        return await self._persist_gate_failure(
            context,
            baseline=baseline,
            candidate_tree_sha=candidate_tree_sha,
            error=error,
        )

    async def persist_submission_gate_audit(
        self,
        context: GraphDispatchContext,
        *,
        phase: str,
        base_tree_sha: str,
        candidate_tree_sha: str,
        status: str,
        failure_fingerprint: str | None,
        report: dict[str, Any],
    ) -> str:
        return await self._persist_gate_audit(
            context,
            phase=phase,
            base_tree_sha=base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
            status=status,
            failure_fingerprint=failure_fingerprint,
            report=report,
        )

    def submission_gate_ownership(
        self, context: GraphDispatchContext, *, base_tree_sha: str, candidate_tree_sha: str
    ) -> GateOwnership:
        return self._gate_ownership(
            context,
            phase="submission",
            base_tree_sha=base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
        )

    async def handle_command_retry_stale(
        self,
        run_id: str,
        observed_position: int,
        command_name: str,
        payload: dict[str, Any],
        *,
        preserve_observed_graph_position: bool = False,
    ) -> GraphCommandResult:
        return await self._command_handler(
            run_id,
            observed_position,
            command_name,
            payload,
            preserve_observed_graph_position=preserve_observed_graph_position,
        )

    async def current_position(self, run_id: str) -> int:
        return await self._position_reader(run_id)

    async def read_projection(self, run_id: str) -> GraphProjection:
        return await self.controller.read_projection(run_id)

    def submission_contract(self, context: GraphDispatchContext) -> SubmissionContract | None:
        return _submission_contract(context)

    def semantic_output_records(
        self, context: GraphDispatchContext, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        return _semantic_output_records_from_submit_args(context, args)

    def output_records_for_submit(
        self, context: GraphDispatchContext, grades: list[Any]
    ) -> list[dict[str, Any]]:
        return _output_records_for_submit(context, grades)

    def requires_submission_quality_gate(self, context: GraphDispatchContext) -> bool:
        return _requires_submission_quality_gate(context)

    def requires_graph_patch_before_submit(self, context: GraphDispatchContext) -> bool:
        return _requires_graph_patch_before_submit(context)

    def authority_file_state_policy(self, context: GraphDispatchContext) -> FileStatePolicy:
        return _authority_file_state_policy(context)

    def authority_cache_policy(self, context: GraphDispatchContext) -> CacheAuthorityPolicy:
        return _authority_cache_policy(context)

    def capture_runner_boundary(
        self,
        worktree_path: str | Path,
        policy: FileStatePolicy,
        cache_policy: CacheAuthorityPolicy,
        label: str | None = None,
        *,
        snapshot_id: str | None = None,
        force_include_paths: list[str] | None = None,
        observed_status: WorktreeStatus | None = None,
        baseline: WorktreeFileStateBaseline | None = None,
    ) -> RunnerBoundaryCapture:
        return _capture_runner_boundary(
            worktree_path,
            policy,
            cache_policy,
            label,
            snapshot_id=snapshot_id,
            force_include_paths=force_include_paths,
            observed_status=observed_status,
            accepted=baseline.accepted if baseline is not None else AcceptedTrees(),
            snapshot_indexes=self._snapshot_indexes,
        )

    def managed_snapshot_id(self, kind: str, execution_id: str) -> str:
        return _managed_snapshot_id(kind, execution_id)

    def callback_conflict_reason(self, events: list[EventEnvelope]) -> str | None:
        return _callback_conflict_reason(events)

    def callback_has_stale_rejection(self, events: list[EventEnvelope]) -> bool:
        return _callback_has_stale_rejection(events)

    def publish_snapshot(
        self, worktree_path: str | Path, prepared: PreparedSnapshot
    ) -> SnapshotResult:
        return publish_snapshot(worktree_path, prepared)

    def crash_barrier_observation(
        self, context: GraphDispatchContext, *, point: str, attempt_state: str
    ) -> CrashBarrierObservation:
        return _crash_barrier_observation(
            context,
            point=cast(CrashBarrierPoint, point),
            attempt_state=cast(Any, attempt_state),
        )


class _GeneralSubmissionRuntimeAdapter:
    """Narrow general/advisory submission port backed by dispatch services."""

    def __init__(
        self,
        *,
        worktree_execution_lock: asyncio.Lock,
        file_state_baselines: dict[str, WorktreeFileStateBaseline],
        snapshot_indexes: SnapshotIndexCache,
        artifact_store: ArtifactStore,
        read_submission_acknowledgement: Callable[
            [GraphDispatchContext], Awaitable[SubmissionAcknowledgement | None]
        ],
        resolve_staged_callback_payload: Callable[..., Awaitable[dict[str, Any]]],
        current_position: Callable[[str], Awaitable[int]],
        read_projection: Callable[[str], Awaitable[GraphProjection]],
        run_worktree_boundary: Callable[..., Awaitable[Any]],
        handle_command_retry_stale: Callable[..., Awaitable[Any]],
        record_close_delivery: Callable[..., Awaitable[RunnerExecutionCloseDelivery | None]],
        load_submission_gate_baseline: Callable[
            [GraphDispatchContext], Awaitable[SubmissionGateBaseline]
        ],
        persist_submission_gate_failure: Callable[..., Awaitable[str | None]],
        persist_submission_gate_audit: Callable[..., Awaitable[str]],
        gate_ownership: Callable[..., GateOwnership],
        crash_barrier: CrashBarrier,
        utcnow: Callable[[], datetime],
        submit_override: Callable[
            [GraphDispatchContext, list[Any], list[dict[str, object]] | None],
            Awaitable[SubmissionAcknowledgement | None],
        ]
        | None = None,
    ) -> None:
        self._worktree_execution_lock = worktree_execution_lock
        self._file_state_baselines = file_state_baselines
        self._snapshot_indexes = snapshot_indexes
        self._artifact_store = artifact_store
        self._read_acknowledgement = read_submission_acknowledgement
        self._staged_payload_resolver = resolve_staged_callback_payload
        self._current_position_reader = current_position
        self._projection_reader = read_projection
        self._worktree_boundary = run_worktree_boundary
        self._command_handler = handle_command_retry_stale
        self._close_delivery_recorder = record_close_delivery
        self._gate_baseline_loader = load_submission_gate_baseline
        self._gate_failure_persister = persist_submission_gate_failure
        self._gate_audit_persister = persist_submission_gate_audit
        self._gate_ownership = gate_ownership
        self._crash_barrier = crash_barrier
        self._utcnow = utcnow
        self._submit_override = submit_override

    @staticmethod
    def _dispatch_context(context: GeneralSubmissionContext) -> GraphDispatchContext:
        if not isinstance(context, GraphDispatchContext):
            raise TypeError("general submission requires a graph dispatch context")
        return context

    @property
    def worktree_execution_lock(self) -> asyncio.Lock:
        return self._worktree_execution_lock

    @property
    def file_state_baselines(self) -> dict[str, WorktreeFileStateBaseline]:
        return self._file_state_baselines

    @property
    def artifact_store(self) -> ArtifactStore:
        return self._artifact_store

    async def read_submission_acknowledgement(
        self, context: GeneralSubmissionContext
    ) -> SubmissionAcknowledgement | None:
        return await self._read_acknowledgement(self._dispatch_context(context))

    async def resolve_staged_callback_payload(
        self, run_id: str, execution_id: str, *, worktree_lock_held: bool
    ) -> dict[str, Any]:
        return await self._staged_payload_resolver(
            run_id, execution_id, worktree_lock_held=worktree_lock_held
        )

    async def current_position(self, run_id: str) -> int:
        return await self._current_position_reader(run_id)

    async def read_projection(self, run_id: str) -> GraphProjection:
        return await self._projection_reader(run_id)

    def utcnow(self) -> datetime:
        return self._utcnow()

    async def staged_close_request(
        self, context: GeneralSubmissionContext
    ) -> RunnerExecutionCloseRequest:
        dispatch_context = self._dispatch_context(context)
        attempt = execution_attempts_view(await self._projection_reader(context.run_id)).get(
            context.execution_id
        )
        if (
            attempt is None
            or attempt.state != "submission_staged"
            or attempt.close_request_id is None
            or attempt.close_deadline_at is None
        ):
            raise ValueError("durably staged execution is missing its close obligation")
        remaining_seconds = (attempt.close_deadline_at - self._utcnow()).total_seconds()
        if remaining_seconds <= 0:
            raise ValueError("staged execution close deadline expired before delivery")
        return RunnerExecutionCloseRequest(
            execution_id=dispatch_context.execution_id,
            close_request_id=attempt.close_request_id,
            remaining_seconds=min(
                180.0,
                float(attempt.close_timeout_seconds or 180),
                remaining_seconds,
            ),
        )

    async def record_close_delivery(
        self,
        context: GeneralSubmissionContext,
        close_request_id: str,
        state: str,
        *,
        transport_session_id: str | None = None,
        reason: str | None = None,
    ) -> RunnerExecutionCloseDelivery | None:
        return await self._close_delivery_recorder(
            self._dispatch_context(context),
            close_request_id,
            state,
            transport_session_id=transport_session_id,
            reason=reason,
        )

    async def run_worktree_boundary(
        self, operation: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        return await self._worktree_boundary(operation, *args, **kwargs)

    async def handle_command_retry_stale(
        self, run_id: str, observed_position: int, command_name: str, payload: dict[str, Any]
    ) -> Any:
        return await self._command_handler(run_id, observed_position, command_name, payload)

    async def load_submission_gate_baseline(
        self, context: GeneralSubmissionContext
    ) -> SubmissionGateBaseline:
        return await self._gate_baseline_loader(self._dispatch_context(context))

    async def persist_submission_gate_failure(
        self,
        context: GeneralSubmissionContext,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> str | None:
        return await self._gate_failure_persister(
            self._dispatch_context(context),
            baseline=baseline,
            candidate_tree_sha=candidate_tree_sha,
            error=error,
        )

    async def persist_submission_gate_audit(
        self,
        context: GeneralSubmissionContext,
        *,
        phase: str,
        base_tree_sha: str,
        candidate_tree_sha: str | None,
        status: str,
        failure_fingerprint: str | None,
        report: dict[str, Any],
    ) -> str:
        return await self._gate_audit_persister(
            self._dispatch_context(context),
            phase=phase,
            base_tree_sha=base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
            status=status,
            failure_fingerprint=failure_fingerprint,
            report=report,
        )

    def submission_gate_ownership(
        self, context: GeneralSubmissionContext, *, base_tree_sha: str, candidate_tree_sha: str
    ) -> GateOwnership:
        return self._gate_ownership(
            self._dispatch_context(context),
            phase="submission",
            base_tree_sha=base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
        )

    async def wait_after_staging(self, context: GeneralSubmissionContext) -> None:
        dispatch_context = self._dispatch_context(context)
        await self._crash_barrier.wait_if_armed(
            run_id=context.run_id,
            execution_id=context.execution_id,
            point="after_staging_pre_witness",
            observation=_crash_barrier_observation(
                dispatch_context,
                point="after_staging_pre_witness",
                attempt_state="submission_staged",
            ),
        )

    def submission_contract(self, context: GeneralSubmissionContext) -> SubmissionContract | None:
        return _submission_contract(self._dispatch_context(context))

    def semantic_output_records(
        self, context: GeneralSubmissionContext, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        return _semantic_output_records_from_submit_args(self._dispatch_context(context), args)

    def output_records_for_submit(
        self, context: GeneralSubmissionContext, grades: list[Any]
    ) -> list[dict[str, object]]:
        return _output_records_for_submit(self._dispatch_context(context), grades)

    def declared_output_contract_error(
        self, context: GeneralSubmissionContext, records: list[dict[str, object]]
    ) -> str | None:
        return _declared_output_contract_error(self._dispatch_context(context), records)

    async def controller_ready_semantic_records(
        self,
        records: list[dict[str, object]],
        projection: GraphProjection,
        store: ArtifactStore,
    ) -> list[dict[str, object]]:
        return await _controller_ready_semantic_artifact_records(records, projection, store)

    def authority_file_state_policy(self, context: GeneralSubmissionContext) -> FileStatePolicy:
        return _authority_file_state_policy(self._dispatch_context(context))

    def authority_cache_policy(self, context: GeneralSubmissionContext) -> Any:
        return _authority_cache_policy(self._dispatch_context(context))

    def capture_runner_boundary(
        self, *args: Any, baseline: WorktreeFileStateBaseline | None = None, **kwargs: Any
    ) -> Any:
        return _capture_runner_boundary(
            *args,
            accepted=baseline.accepted if baseline is not None else AcceptedTrees(),
            snapshot_indexes=self._snapshot_indexes,
            **kwargs,
        )

    def managed_snapshot_id(self, kind: str, execution_id: str) -> str:
        return _managed_snapshot_id(kind, execution_id)

    def callback_conflict_reason(self, events: Any) -> str | None:
        return _callback_conflict_reason(events)

    def requires_submission_quality_gate(self, context: GeneralSubmissionContext) -> bool:
        return _requires_submission_quality_gate(self._dispatch_context(context))

    def requires_graph_patch_before_submit(self, context: GeneralSubmissionContext) -> bool:
        return _requires_graph_patch_before_submit(self._dispatch_context(context))

    async def submit_override(
        self,
        context: GeneralSubmissionContext,
        grades: list[Any],
        output_records: list[dict[str, object]] | None,
    ) -> tuple[bool, SubmissionAcknowledgement | None]:
        if self._submit_override is None:
            return False, None
        return True, await self._submit_override(
            self._dispatch_context(context), grades, output_records
        )


class _CompletionRuntimeAdapter:
    """Lower-level runtime effects used by the completion owner."""

    def __init__(
        self,
        *,
        worktree_execution_lock: asyncio.Lock,
        read_projection: Callable[[str], Awaitable[GraphProjection]],
        current_position: Callable[[str], Awaitable[int]],
        ensure_previous_writer_gone: Callable[[str, str], Awaitable[None]],
        handle_command_retry_stale: Callable[..., Awaitable[GraphCommandResult]],
        file_state_baselines: Mapping[str, WorktreeFileStateBaseline],
        snapshot_indexes: SnapshotIndexCache,
        run_worktree_boundary: Callable[..., Awaitable[Any]],
        artifact_store: ArtifactStore,
        record_gatekeeper_verdicts: Callable[
            [GraphDispatchContext, int, list[EventEnvelope]], Awaitable[None]
        ],
    ) -> None:
        self._lock = worktree_execution_lock
        self._read_projection = read_projection
        self._read_current_position = current_position
        self._ensure_previous_writer_gone = ensure_previous_writer_gone
        self._handle_command = handle_command_retry_stale
        self._file_state_baselines = file_state_baselines
        self._snapshot_indexes = snapshot_indexes
        self._run_boundary = run_worktree_boundary
        self._artifact_store = artifact_store
        self._record_verdicts = record_gatekeeper_verdicts

    @property
    def worktree_execution_lock(self) -> asyncio.Lock:
        return self._lock

    async def read_projection(self, run_id: str) -> GraphProjection:
        return await self._read_projection(run_id)

    async def current_position(self, run_id: str) -> int:
        return await self._read_current_position(run_id)

    async def ensure_previous_writer_gone(self, run_id: str, execution_id: str) -> None:
        await self._ensure_previous_writer_gone(run_id, execution_id)

    async def handle_command_retry_stale(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object],
    ) -> GraphCommandResult:
        return await self._handle_command(run_id, expected_position, command_type, payload)

    def file_state_baseline(self, execution_id: str) -> WorktreeFileStateBaseline | None:
        return self._file_state_baselines.get(execution_id)

    def authority_file_state_policy(self, context: CompletionContext) -> FileStatePolicy:
        return _authority_file_state_policy(cast(GraphDispatchContext, context))

    async def capture_file_state(
        self,
        context: CompletionContext,
        *,
        policy: FileStatePolicy,
        baseline: WorktreeFileStateBaseline | None,
    ) -> FileStateBoundaryResult:
        return await self._run_boundary(
            capture_file_state_boundary,
            worktree_path=context.worktree_path,
            run_id=context.run_id,
            node_id=context.node_id,
            execution_id=context.execution_id,
            base_snapshot_id=context.base_snapshot_id,
            policy=policy,
            baseline=baseline,
            lock_held=True,
        )

    async def capture_runner_boundary(
        self,
        context: CompletionContext,
        *,
        label: Literal["final", "recovery", "checkpoint"],
        force_include_paths: list[str] | None = None,
        observed_status: WorktreeStatus | None = None,
    ) -> RunnerBoundaryCapture:
        baseline = self._file_state_baselines.get(context.execution_id)
        accepted = (
            baseline.accepted
            if baseline is not None
            # After a restart only the run's history still knows them.
            else accepted_trees(await self._read_projection(context.run_id), context.execution_id)
        )
        return await self._run_boundary(
            _capture_runner_boundary,
            context.worktree_path,
            _authority_file_state_policy(cast(GraphDispatchContext, context)),
            _authority_cache_policy(cast(GraphDispatchContext, context)),
            label,
            snapshot_id=_managed_snapshot_id(label, context.execution_id),
            force_include_paths=force_include_paths,
            observed_status=observed_status,
            accepted=accepted,
            snapshot_indexes=self._snapshot_indexes,
            lock_held=True,
        )

    async def publish_snapshot(self, worktree_path: str, snapshot: PreparedSnapshot) -> None:
        await self._run_boundary(publish_snapshot, worktree_path, snapshot, lock_held=True)

    async def verify_snapshot(
        self,
        worktree_path: str,
        snapshot_id: str,
        *,
        expected_ref: str,
        expected_commit_sha: str,
        expected_tree_sha: str,
    ) -> None:
        await self._run_boundary(
            verify_snapshot_ref,
            worktree_path,
            snapshot_id,
            expected_ref=expected_ref,
            expected_commit_sha=expected_commit_sha,
            expected_tree_sha=expected_tree_sha,
            lock_held=True,
        )

    async def read_artifact(self, ref: StoredArtifactRef, *, worktree_lock_held: bool) -> bytes:
        return await self._run_boundary(
            self._artifact_store.read,
            ref,
            lock_held=worktree_lock_held,
            offload=False,
        )

    def callback_conflict_reason(self, events: list[EventEnvelope]) -> str | None:
        return _callback_conflict_reason(events)

    def callback_has_stale_rejection(self, events: list[EventEnvelope]) -> bool:
        return _callback_has_stale_rejection(events)

    def work_result_controller_records(
        self,
        context: CompletionContext,
        *,
        answer: dict[str, Any],
        decision_request_id: str,
        snapshot_id: str,
        snapshot_ref: str | None,
        commit_sha: str | None,
        tree_sha: str,
        boundary_entries: list[RunnerBoundaryEntry] | tuple[RunnerBoundaryEntry, ...],
        runtime_file_state: FileStateRecord | None,
    ) -> list[dict[str, Any]]:
        return _work_result_controller_records(
            cast(GraphDispatchContext, context),
            answer=answer,
            decision_request_id=decision_request_id,
            snapshot_id=snapshot_id,
            snapshot_ref=snapshot_ref,
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            boundary_entries=boundary_entries,
            runtime_file_state=runtime_file_state,
        )

    async def record_gatekeeper_verdicts(
        self,
        context: CompletionContext,
        projection_position: int,
        accepted_events: list[EventEnvelope],
    ) -> None:
        await self._record_verdicts(
            cast(GraphDispatchContext, context), projection_position, accepted_events
        )


class GraphDispatchExecutor(SideEffectExecutor):
    """Start graph-leased agent executions from durable outbox items."""

    _general_submission_override: (
        Callable[
            [GraphDispatchContext, list[Any], list[dict[str, object]] | None],
            Awaitable[SubmissionAcknowledgement | None],
        ]
        | None
    ) = None
    _managed_execution_override: bool | None = None

    def _general_submission_runtime(
        self,
        *,
        submit_override: Callable[
            [GraphDispatchContext, list[Any], list[dict[str, object]] | None],
            Awaitable[SubmissionAcknowledgement | None],
        ]
        | None = None,
    ) -> _GeneralSubmissionRuntimeAdapter:
        return _GeneralSubmissionRuntimeAdapter(
            worktree_execution_lock=self._worktree_execution_lock,
            file_state_baselines=self._file_state_baselines,
            snapshot_indexes=self._snapshot_indexes,
            artifact_store=self._artifact_store,
            read_submission_acknowledgement=self._read_submission_acknowledgement,
            resolve_staged_callback_payload=self._completion.resolve_staged_payload,
            current_position=self._current_position,
            read_projection=self._controller.read_projection,
            run_worktree_boundary=self._run_worktree_boundary,
            handle_command_retry_stale=self._handle_command_retry_stale,
            record_close_delivery=self._record_close_delivery,
            load_submission_gate_baseline=self._load_submission_gate_baseline,
            persist_submission_gate_failure=self._persist_submission_gate_failure,
            persist_submission_gate_audit=self._persist_submission_gate_audit,
            gate_ownership=self._gate_ownership,
            crash_barrier=self._crash_barrier,
            utcnow=self._utcnow,
            submit_override=submit_override,
        )

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        controller: GraphController,
        agent_factory: GraphAgentFactory,
        *,
        worktree_path: str | Path,
        artifact_store: ArtifactStore,
        running_executions: dict[str, asyncio.Task[None]] | None = None,
        process_registry: GraphProcessRegistry | None = None,
        residue_classifier: ResidueClassifier | None = None,
        max_gatekeeper_items_per_boundary: int = 20,
        on_agent_output: Callable[[GraphDispatchContext, list[str]], Awaitable[None]] | None = None,
        on_agent_usage: Callable[[GraphDispatchContext, Any], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] = perf_counter,
        graph_mcp_registry: "GraphMcpExecutionRegistry | None" = None,
        base_url: str = "http://localhost:8000",
        file_state_baselines: dict[str, WorktreeFileStateBaseline] | None = None,
        snapshot_indexes: SnapshotIndexCache | None = None,
        worktree_execution_lock: asyncio.Lock | None = None,
        runner_recovery_restorer: RunnerRecoveryRestorer = restore_paths,
        runtime_boundary_capability: RuntimeBoundaryCapability | None = None,
        utcnow: Callable[[], datetime] | None = None,
        crash_barrier: CrashBarrier | None = None,
        agent_dispatch_admission: Callable[[str], Awaitable[bool]] | None = None,
        runner_health_interval: float = 30.0,
        check_process_group_signaler: Callable[[int, int], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._controller = controller
        self._runtime_boundary_capability = (
            runtime_boundary_capability
            if runtime_boundary_capability is not None
            else getattr(controller, "_runtime_boundary_capability", RuntimeBoundaryCapability())
        )
        self._agent_factory = agent_factory
        self._worktree_path = str(worktree_path)
        self._artifact_store = artifact_store
        self._running = running_executions if running_executions is not None else {}
        self._active_runner_calls: set[str] = set()
        self._recovery_cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._process_registry = process_registry
        self._process_owner = (
            process_registry if isinstance(process_registry, RunnerProcessOwner) else None
        )
        self._residue_classifier = residue_classifier
        self._max_gatekeeper_items_per_boundary = max_gatekeeper_items_per_boundary
        self._on_agent_output = on_agent_output
        self._on_agent_usage = on_agent_usage
        self._monotonic = monotonic
        self._graph_mcp_registry = graph_mcp_registry
        self._base_url = base_url.rstrip("/")
        self._file_state_baselines = (
            file_state_baselines if file_state_baselines is not None else {}
        )
        self._snapshot_indexes = (
            snapshot_indexes if snapshot_indexes is not None else SnapshotIndexCache()
        )
        self._worktree_execution_lock = (
            worktree_execution_lock if worktree_execution_lock is not None else asyncio.Lock()
        )
        self._worktree_mutations = WorktreeMutationCoordinator()
        self._utcnow = utcnow or controller.now
        self._crash_barrier = crash_barrier or DisabledCrashBarrier()
        self._agent_dispatch_admission = agent_dispatch_admission
        self._check_process_group_signaler = check_process_group_signaler
        self._retained_check_execution: str | None = None
        if runner_health_interval <= 0:
            raise ValueError("runner_health_interval must be positive")
        self._runner_health_interval = runner_health_interval
        self._snapshot_publication = SnapshotPublicationEffect(
            worktree_path=self._worktree_path,
            worktree_execution_lock=self._worktree_execution_lock,
            run_worktree_boundary=self._run_worktree_boundary,
        )
        self._snapshot_cleanup = SnapshotCleanupEffect(
            worktree_path=self._worktree_path,
            worktree_execution_lock=self._worktree_execution_lock,
            read_projection=self._controller.read_projection,
            run_worktree_boundary=self._run_worktree_boundary,
            current_position=self._current_position,
            handle_command_retry_stale=self._handle_command_retry_stale,
        )
        self._runner_recovery = RunnerRecoveryEffect(
            worktree_path=self._worktree_path,
            worktree_execution_lock=self._worktree_execution_lock,
            read_projection=self._controller.read_projection,
            run_worktree_boundary=self._run_worktree_boundary,
            current_position=self._current_position,
            handle_command_retry_stale=self._handle_command_retry_stale,
            quiesce_previous_writer=self._ensure_previous_writer_gone,
            restorer=runner_recovery_restorer,
        )
        self._completion = GraphCompletionCoordinator(
            _CompletionRuntimeAdapter(
                worktree_execution_lock=self._worktree_execution_lock,
                read_projection=self._controller.read_projection,
                current_position=self._current_position,
                ensure_previous_writer_gone=self._ensure_previous_writer_gone,
                handle_command_retry_stale=self._handle_command_retry_stale,
                file_state_baselines=self._file_state_baselines,
                snapshot_indexes=self._snapshot_indexes,
                run_worktree_boundary=self._run_worktree_boundary,
                artifact_store=self._artifact_store,
                record_gatekeeper_verdicts=self._record_gatekeeper_verdicts,
            )
        )

    async def _run_worktree_boundary(
        self,
        operation: Callable[..., Any],
        /,
        *args: object,
        lock_held: bool = False,
        offload: bool = True,
        **kwargs: object,
    ) -> Any:
        """Run one worktree/CAS boundary off-loop and cancellation-safely.

        ``asyncio.to_thread`` alone is not cancellation safe: cancelling its
        waiter does not stop the underlying thread, so an enclosing
        ``asyncio.Lock`` context could release while Git or filesystem mutation
        is still in flight.  This helper shields the thread and, if cancellation
        wins, waits for that exact operation to finish before propagating
        cancellation.  Therefore the per-worktree lock remains held for the
        complete physical boundary.

        ``lock_held`` is used by the serialized runner/callback path, including
        MCP callbacks that execute in a different asyncio task while the runner
        task owns the shared lock.  Direct recovery/finalization test seams leave
        it false and acquire the same lock here.
        """

        async def run_and_drain_cancellation() -> Any:
            worker = (
                asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
                if offload
                else asyncio.ensure_future(cast(Awaitable[Any], operation(*args, **kwargs)))
            )
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        # A second cancellation request must not release the
                        # worktree lock while the first thread is still active.
                        continue
                    except BaseException:
                        break
                if worker.done() and not worker.cancelled():
                    # Retrieve a losing thread exception so it is not reported
                    # as an unhandled task; cancellation remains authoritative.
                    try:
                        worker.result()
                    except BaseException:
                        pass
                raise

        if lock_held:
            return await run_and_drain_cancellation()
        async with self._worktree_execution_lock:
            return await run_and_drain_cancellation()

    async def _dispatch_runner_close(self, item: OutboxItem) -> None:
        """Settle a staged close obligation without sending an ambiguous stop twice."""
        execution_id = item.payload.get("execution_id")
        close_request_id = item.payload.get("close_request_id")
        if not isinstance(execution_id, str) or not isinstance(close_request_id, str):
            raise ValueError("runner_close effect lacks exact execution identity")
        projection = await self._controller.read_projection(item.run_id)
        attempt = execution_attempts_view(projection).get(execution_id)
        if attempt is None or attempt.close_request_id != close_request_id:
            raise ValueError("runner_close effect does not match a staged attempt")
        local_task = self._running.get(execution_id)
        if local_task is not None and not local_task.done():
            # The managed callback owns exact delivery while its runner is
            # active. Waiting here would hold the driver's outbox tick behind
            # that runner's worktree lock.
            raise OutboxDeliveryDeferred
        if self._process_registry is not None and self._process_registry.is_running(execution_id):
            # A replacement executor has no entry in ``_running``. The shared
            # registry can still own an in-process writer from the old runtime.
            await self._ensure_previous_writer_gone(item.run_id, execution_id)
        if attempt.state in {"recovered", "finalized"}:
            return
        async with self._session_factory() as session:
            observation = await self._latest_close_delivery(session, item.run_id, close_request_id)
        if observation is not None and observation.state in {
            "stop_sent",
            "already_completed",
        }:
            return
        if attempt.state == "recovery_requested":
            return
        context = await self._reattached_execution_context(item.run_id, attempt)
        await self._ensure_previous_writer_gone(item.run_id, execution_id)
        async with self._owned_worktree_execution(context, ExecutionCancellation()):
            await self._completion.request_runner_recovery(
                context,
                "runner_died",
                error_detail=(
                    "runner close delivery was ambiguous"
                    if observation is not None
                    else "runner close owner unavailable after durable staging"
                ),
                worktree_lock_held=True,
            )

    async def _ensure_previous_writer_gone(
        self,
        run_id: str,
        execution_id: str,
        *,
        require_durable_previous: bool = False,
    ) -> None:
        """Make sure no earlier runner for this execution can still write.

        In this runtime a runner is its ``execute()`` task, so wait for the
        local owner to finish. For an earlier server's reported process, stop
        the exact root and confirm exit before permitting worktree reuse.
        """
        from orchestrator.workflow import GraphRunnerRuntimeObserved

        local_task = self._running.get(execution_id)
        current_task = asyncio.current_task()
        is_owner_cleanup = self._recovery_cleanup_tasks.get(execution_id) is current_task
        if (
            local_task is not None
            and not local_task.done()
            and local_task is not current_task
            and not is_owner_cleanup
        ):
            raise ProcessQuiescenceError(f"execution {execution_id} is active in this runtime")
        if execution_id in self._active_runner_calls:
            raise ProcessQuiescenceError(f"execution {execution_id} runner has not unwound")
        if self._process_registry is not None:
            await self._process_registry.quiesce_execution(execution_id)

        local_owner_joined = (local_task is current_task or is_owner_cleanup) and not (
            require_durable_previous
        )
        check_owner = await latest_workspace_owner(
            self._session_factory,
            run_id,
            check_ownership_id(execution_id),
            GraphCheckWorkspaceObserved,
        )
        if check_owner is not None:
            await self._validate_check_owner(run_id, check_owner)
            if check_owner.execution_id != execution_id or check_owner.state != "workspace_settled":
                raise ProcessQuiescenceError(f"check ownership is unsettled for {execution_id}")
            require_check_process_settled(check_owner)
            return
        async with self._session_factory() as session:
            rows = list(
                await session.scalars(
                    select(EventV2Model)
                    .where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "graph_runner_runtime_observed",
                        func.json_extract(EventV2Model.payload, "$.execution_id") == execution_id,
                    )
                    .order_by(EventV2Model.position.desc())
                    .limit(65)
                )
            )
        if not rows:
            if local_owner_joined:
                # This joined local owner knows it has not admitted a runner.
                await self._settle_previous_gate(run_id, execution_id, local_owner_joined=True)
                return
            # Preserve the precise historical gate diagnostic without cleaning
            # anything until the runner's own quiescence is established.
            if (
                await latest_gate_ownership(
                    self._session_factory, run_id=run_id, execution_id=execution_id
                )
                is None
            ):
                await self._require_preownership_gate_evidence(run_id, execution_id)
            raise ProcessQuiescenceError(
                f"execution {execution_id} has no durable runner ownership evidence"
            )
        if len(rows) > 64:
            raise ProcessQuiescenceError(
                f"execution {execution_id} has too many runner observations to prove quiescence"
            )
        observations = [
            GraphRunnerRuntimeObserved.model_validate(json.loads(row.payload)) for row in rows
        ]
        observation = observations[0]
        if observation.state == "preparing" and observation.capability_mode is None:
            raise ProcessQuiescenceError(
                f"execution {execution_id} has an unverified runner preparation claim"
            )
        if observation.state in {"non_process_owning", "non_process_exited"} and (
            observation.capability_mode != "non_process_owning"
        ):
            # Prior releases wrote this state even for process-owning runners.
            # The state alone is therefore not proof of its declared capability.
            raise ProcessQuiescenceError(
                f"execution {execution_id} has an unverified non-process ownership claim"
            )
        if observation.state not in {
            "preparing",
            "non_process_owning",
            "non_process_exited",
            "never_started",
        }:
            if (
                observation.pid is None
                or observation.process_create_time is None
                or observation.command_sha256 is None
            ):
                raise ProcessQuiescenceError(
                    f"execution {execution_id} reported an incomplete runner process identity"
                )
        # A CLI turn may report more than one owned root. A later receipt does
        # not prove that an earlier reported process has exited.
        identities = {
            RunnerProcessIdentity(item.pid, item.process_create_time, item.command_sha256)
            for item in observations
            if item.pid is not None
            and item.process_create_time is not None
            and item.command_sha256 is not None
        }
        for identity in sorted(identities, key=lambda item: (item.pid, item.create_time)):
            await stop_reported_runner_process(identity)
        await self._settle_previous_gate(
            run_id,
            execution_id,
            local_owner_joined=local_owner_joined,
        )

    async def _validate_check_owner(self, run_id: str, event: GraphCheckWorkspaceObserved) -> None:
        projection = await self._controller.read_projection(run_id)
        lease = leases_view(projection).get(event.lease_id)
        if (
            event.run_id != run_id
            or event.ownership_id != check_ownership_id(event.execution_id)
            or event.source_worktree != str(Path(self._worktree_path).resolve())
            or node_kinds_view(projection).get(event.node_id) != "check"
            or lease is None
            or lease.node_id != event.node_id
            or lease.execution_id != event.execution_id
            or lease.generation != event.lease_generation
        ):
            raise ProcessQuiescenceError("check workspace has no matching durable execution owner")

    async def settled_check_execution(
        self, run_id: str, node_id: str, lease_id: str, execution_id: str, generation: int
    ) -> bool:
        event = await latest_workspace_owner(
            self._session_factory,
            run_id,
            check_ownership_id(execution_id),
            GraphCheckWorkspaceObserved,
        )
        if event is None:
            return False
        await self._validate_check_owner(run_id, event)
        if (event.node_id, event.lease_id, event.execution_id, event.lease_generation) != (
            node_id,
            lease_id,
            execution_id,
            generation,
        ):
            raise ProcessQuiescenceError("check workspace conflicts with its recovered lease")
        if event.state != "workspace_settled":
            raise ProcessQuiescenceError(f"check workspace at {event.checkout} remains reserved")
        require_check_process_settled(event)
        return True

    async def _reconcile_check_workspace(
        self, event: GraphCheckWorkspaceObserved, *, wait_for_check_exit: bool
    ) -> None:
        await self._validate_check_owner(event.run_id, event)
        ownership = CheckWorkspaceOwnership(
            self._session_factory,
            run_id=event.run_id,
            node_id=event.node_id,
            execution_id=event.execution_id,
            lease_id=event.lease_id,
            lease_generation=event.lease_generation,
            now=self._utcnow,
            initial=event,
        )
        try:
            if self._process_registry is not None and self._process_registry.is_running(
                event.execution_id
            ):
                raise ProcessQuiescenceError(
                    f"check execution {event.execution_id} still has a runtime owner"
                )
            if self._retained_check_execution is not None:
                raise ProcessQuiescenceError(
                    f"local check worktree ownership is retained by {self._retained_check_execution}; "
                    "restart the executor to reconcile ownership"
                )
            async with self._worktree_execution_lock:
                if wait_for_check_exit:
                    await ownership.wait_for_supervisor_exit()
                await settle_owned_check_workspace(
                    self._worktree_path, ownership, worktree_boundary=self._run_worktree_boundary
                )
        except ProcessQuiescenceError as exc:
            await ownership.unconfirmed(str(exc))
            raise

    async def reconcile_semantic_workspaces(
        self, run_id: str, *, wait_for_check_exit: bool = False
    ) -> None:
        """Fence unresolved semantic and check workspaces before restart Git effects."""
        workspaces = await latest_workspace_owners(self._session_factory, run_id)
        for event in workspaces:
            if event.state == "workspace_settled":
                continue
            local_task = self._running.get(event.execution_id)
            if local_task is not None and not local_task.done():
                # This executor's live owner still serializes its own checkout.
                continue
            if isinstance(event, GraphCheckWorkspaceObserved):
                await self._reconcile_check_workspace(
                    event, wait_for_check_exit=wait_for_check_exit
                )
                continue
            ownership = SemanticWorkspaceOwnership(
                self._session_factory,
                run_id=run_id,
                node_id=event.node_id,
                execution_id=event.execution_id,
                lease_id=event.lease_id,
                lease_generation=event.lease_generation,
                now=self._utcnow,
                initial=event,
            )
            try:
                root, checkout = semantic_workspace_paths(event)
                projection = await self._controller.read_projection(run_id)
                attempt = execution_attempts_view(projection).get(event.execution_id)
                if attempt is None or (
                    attempt.node_id != event.node_id
                    or attempt.lease_id != event.lease_id
                    or attempt.lease_generation != event.lease_generation
                ):
                    raise ProcessQuiescenceError(
                        "semantic workspace has no matching durable execution owner"
                    )
                if event.state in {"workspace_preparing", "workspace_cleanup"}:
                    raise ProcessQuiescenceError(
                        f"semantic workspace {event.state} was interrupted before its Git "
                        f"operation settled at {checkout}; the workspace remains reserved"
                    )
                await self._ensure_previous_writer_gone(run_id, event.execution_id)
                # Joining a previous local owner may already have completed its
                # cleanup and written a newer receipt for this exact workspace.
                current = await latest_semantic_workspace(
                    self._session_factory, run_id, event.ownership_id
                )
                if current is None:
                    raise ProcessQuiescenceError("semantic workspace ownership disappeared")
                if not same_semantic_workspace_owner(event, current):
                    raise ProcessQuiescenceError("semantic workspace owner identity changed")
                if current.state == "workspace_settled":
                    continue
                if current.state != "workspace_ready":
                    raise ProcessQuiescenceError(
                        "semantic workspace changed while joining its previous owner"
                    )
                ownership = SemanticWorkspaceOwnership(
                    self._session_factory,
                    run_id=run_id,
                    node_id=current.node_id,
                    execution_id=current.execution_id,
                    lease_id=current.lease_id,
                    lease_generation=current.lease_generation,
                    now=self._utcnow,
                    initial=current,
                )
                async with self._worktree_execution_lock:
                    await cleanup_read_only_execution_workspace(
                        source_worktree=self._worktree_path,
                        workspace=ReadOnlyExecutionWorkspace(
                            root=root, checkout=checkout, environment={}
                        ),
                        ownership=ownership,
                    )
            except ProcessQuiescenceError as exc:
                if not await ownership.unconfirmed(str(exc)):
                    current = await latest_semantic_workspace(
                        self._session_factory, run_id, event.ownership_id
                    )
                    if (
                        current is not None
                        and same_semantic_workspace_owner(event, current)
                        and current.state == "workspace_settled"
                    ):
                        continue
                raise

    def _gate_ownership(
        self,
        context: GraphDispatchContext,
        *,
        phase: Literal["baseline", "submission"],
        base_tree_sha: str,
        candidate_tree_sha: str | None,
        initial: GateOwnershipEvidence | None = None,
    ) -> GateOwnership:
        async def write(evidence: GateOwnershipEvidence) -> None:
            await self._persist_submission_gate_audit(
                context,
                phase="gate_ownership",
                base_tree_sha=base_tree_sha,
                candidate_tree_sha=candidate_tree_sha,
                status=evidence.state,
                failure_fingerprint=None,
                report=evidence.model_dump(mode="json"),
            )

        return GateOwnership(phase=phase, write=write, initial=initial)

    async def _settle_previous_gate(
        self, run_id: str, execution_id: str, *, local_owner_joined: bool = False
    ) -> None:
        """Require canonical gate process and workspace settlement before reuse."""
        latest = await latest_gate_ownership(
            self._session_factory, run_id=run_id, execution_id=execution_id
        )
        if latest is None:
            # A current execution's exact joined cleanup knows whether it ever
            # launched a gate. Missing historical receipts remain ambiguous to
            # a replacement executor and must still fail closed there.
            if not local_owner_joined:
                await self._require_preownership_gate_evidence(run_id, execution_id)
            return
        event, evidence = latest
        if evidence.state == "workspace_settled":
            return
        ensure_gate_process_group_gone(evidence)
        root, checkout = gate_workspace_from_evidence(evidence)
        projection = await self._controller.read_projection(run_id)
        attempt = execution_attempts_view(projection).get(execution_id)
        if attempt is None or attempt.node_id != event.node_id:
            raise ProcessQuiescenceError("gate ownership has no matching execution attempt")
        context = await self._reattached_execution_context(run_id, attempt)
        ownership = self._gate_ownership(
            context,
            phase=evidence.phase,
            base_tree_sha=event.base_tree_sha,
            candidate_tree_sha=event.candidate_tree_sha,
            initial=evidence,
        )
        if evidence.state not in {"workspace_ready", "process_settled"}:
            await ownership.process_settled()
        ownership.require_workspace(root, checkout)
        await ownership.workspace_cleanup()
        ownership.require_workspace(root, checkout)
        await cleanup_read_only_execution_workspace(
            source_worktree=self._worktree_path,
            workspace=ReadOnlyExecutionWorkspace(root=root, checkout=checkout, environment={}),
        )
        await ownership.workspace_settled()

    async def _require_preownership_gate_evidence(self, run_id: str, execution_id: str) -> None:
        """Refuse to invent stop evidence for a baseline predating gate receipts."""
        from orchestrator.db import GraphSubmissionGateAuditRepository
        from orchestrator.workflow import GraphRunnerRuntimeObserved

        projection = await self._controller.read_projection(run_id)
        attempt = execution_attempts_view(projection).get(execution_id)
        if attempt is None or attempt.state != "baseline_captured":
            return
        if node_kinds_view(projection).get(attempt.node_id) != "worker":
            return
        context = await self._reattached_execution_context(run_id, attempt)
        async with self._session_factory() as session:
            baseline = await GraphSubmissionGateAuditRepository(session).latest_baseline(
                run_id, execution_id
            )
            row = await session.scalar(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed",
                    func.json_extract(EventV2Model.payload, "$.execution_id") == execution_id,
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        if baseline is not None:
            try:
                await self._find_submission_gate_baseline(context)
            except SubmissionQualityGateError as exc:
                raise ProcessQuiescenceError(
                    f"execution {execution_id} has an invalid gate baseline receipt: {exc}"
                ) from exc
            return
        if row is not None:
            try:
                observation = GraphRunnerRuntimeObserved.model_validate_json(row.payload)
            except ValidationError as exc:
                raise ProcessQuiescenceError(
                    f"execution {execution_id} has an invalid runner observation"
                ) from exc
            if (
                observation.node_id == attempt.node_id
                and observation.lease_id == attempt.lease_id
                and observation.lease_generation == attempt.lease_generation
                and (
                    (observation.state == "preparing" and observation.capability_mode is not None)
                    or observation.state
                    in {
                        "exact_identity_available",
                        "non_process_owning",
                        "non_process_exited",
                        "process_tree_quiesced",
                        "exited",
                    }
                )
            ):
                return
        if attempt.baseline_commit_sha is None:
            raise ProcessQuiescenceError(
                f"execution {execution_id} has no gate ownership or exact baseline commit; "
                "the worktree remains reserved"
            )
        try:
            commands = await asyncio.to_thread(
                resolve_submission_gate_commands_at_snapshot,
                node_payload=context.node_payload,
                dynamic_feature=routine_snapshot_dynamic_feature_view(context.graph_projection),
                worktree_path=self._worktree_path,
                snapshot_commit_sha=attempt.baseline_commit_sha,
            )
        except SubmissionQualityGateError as exc:
            raise ProcessQuiescenceError(
                f"cannot establish the gate contract for execution {execution_id}: {exc}"
            ) from exc
        if commands:
            raise ProcessQuiescenceError(
                f"execution {execution_id} has configured gate commands but no durable gate "
                "process receipt, completed baseline audit, or runner observation; "
                "the worktree remains reserved"
            )

    async def dispatch(self, item: OutboxItem) -> None:
        if item.kind == "runner_close":
            await self._dispatch_runner_close(item)
            return
        if item.kind == "snapshot_publish":
            execution_id = item.payload.get("execution_id")
            if isinstance(execution_id, str):
                local_task = self._running.get(execution_id)
                if local_task is not None and not local_task.done():
                    raise OutboxDeliveryDeferred
            async with self._worktree_execution_lock:
                await self._dispatch_snapshot_publish(item, worktree_lock_held=True)
            return
        if item.kind == "snapshot_cleanup":
            async with self._worktree_execution_lock:
                await self._dispatch_snapshot_cleanup(item, worktree_lock_held=True)
            return
        if item.kind == "runner_recovery":
            async with self._worktree_execution_lock:
                await self._dispatch_runner_recovery(item, worktree_lock_held=True)
            return
        if item.kind == "validation_environment_resolution":
            async with self._worktree_execution_lock:
                await self._dispatch_validation_environment_resolution(item)
            return
        if item.kind != "agent_dispatch":
            return

        try:
            context = await self._build_dispatch_context(item)
        except (
            AgentNotFoundError,
            AgentConfigError,
            DecisionContractResolutionError,
            RevisionEvidenceError,
            InvalidExecutionContractError,
        ) as exc:
            await self._dispatch_failed(
                item.run_id,
                node_id=str(item.payload["node_id"]),
                lease_id=str(item.payload["lease_id"]),
                execution_id=str(item.payload["execution_id"]),
                lease_generation=_payload_int(item.payload, "generation"),
                reason=str(exc),
                error_class=(
                    "agent_binding_missing"
                    if isinstance(exc, AgentNotFoundError)
                    else "invalid_execution_contract"
                ),
            )
            return
        if not await self._agent_dispatch_is_allowed(context.run_id):
            return
        lease = leases_view(context.graph_projection).get(context.lease_id)
        if lease is not None and lease.state != "active":
            return
        try:
            prepared_execution = None
            if context.node_kind not in {"check", "join", "final_gate"}:
                if context.node_kind == "verifier":
                    context = await self._prepare_candidate_reads(context)
                prompt, summary = _prompts.prepare_runner_prompt(context)
                prepared_execution = self._execution_context(context, rendered_prompt=prompt)
                if _requires_submission_quality_gate(context):
                    resolve_submission_gate_applicability(
                        context.node_payload,
                        node_id=context.node_id,
                        graph_projection=context.graph_projection,
                    )
                context = replace(
                    context,
                    prepared_execution_json=prepared_execution.model_dump_json(),
                    prepared_prompt_summary_json=json.dumps(summary),
                )
            if is_reliable_plan_planner(
                node_kind=context.node_kind,
                node_payload=context.node_payload,
            ):
                execution_context = prepared_execution or self._execution_context(context)
                preflight = getattr(self._agent_factory, "preflight", None)
                if not callable(preflight):
                    raise ReliablePlanToolPreflightError(
                        invalid_tools={
                            name: (
                                "selected graph agent factory does not expose a concrete "
                                "tool-catalog preflight"
                            )
                            for name in RELIABLE_PLAN_REQUIRED_TOOL_NAMES
                        }
                    )
                preflight(
                    context,
                    execution_context,
                    graph_mcp_available=self._graph_mcp_registry is not None,
                )
        except (
            AgentConfigError,
            DecisionContractResolutionError,
            RevisionEvidenceError,
            InvalidExecutionContractError,
        ) as exc:
            await self._dispatch_failed(
                context.run_id,
                node_id=context.node_id,
                lease_id=context.lease_id,
                execution_id=context.execution_id,
                lease_generation=context.lease_generation,
                reason=str(exc),
                error_class="invalid_execution_contract",
            )
            return
        existing = self._running.get(context.execution_id)
        if existing is not None and not existing.done():
            return
        if context.node_kind == "check" and (context.dispatch_delivery_attempts or 0) > 1:
            raise ProcessQuiescenceError(
                f"check execution {context.execution_id} requires ownership reconciliation before retry"
            )
        durable_attempt = execution_attempts_view(context.graph_projection).get(
            context.execution_id
        )
        if durable_attempt is not None and durable_attempt.state in {
            "recovery_requested",
            "recovered",
            "finalized",
        }:
            # Context assembly loads the latest durable projection.  Startup
            # recovery may redeliver the original agent-dispatch row after the
            # child died, or after finalization committed but before the outbox
            # acknowledgement reached its owner.  The durable attempt is the
            # idempotency authority; never create a second runner for an
            # execution that already has a terminal outcome.
            return

        if durable_attempt is not None and self._managed_execution_override is not False:
            async with self._session_factory() as budget_session:
                prior_budget = await read_execution_budget_state(
                    budget_session,
                    context.run_id,
                    execution_id=context.execution_id,
                    node_id=context.node_id,
                    now=self._utcnow(),
                )
            if prior_budget is not None and prior_budget.policy.max_executions_per_node is not None:
                # A durable baseline spends the physical-start reservation.
                # Redelivery after a crash may recover it, never replay it as
                # another model call under the same execution identifier.
                error = GraphExecutionBudgetExhaustedError(
                    "graph_execution_budget_exhausted: durable execution baseline already owns its model start"
                )
                await self._record_managed_runner_error(context, error)
                await self._ensure_previous_writer_gone(context.run_id, context.execution_id)
                async with self._owned_worktree_execution(context, ExecutionCancellation()):
                    await self._completion.request_runner_recovery(
                        context,
                        "runner_died",
                        error_detail=str(error),
                        retry_after_recovery=False,
                        worktree_lock_held=True,
                    )
                return

        registry = self._process_owner
        cancellation = ExecutionCancellation()
        try:
            await self._require_execution_budget(context, starting=True)
        except GraphExecutionBudgetExhaustedError as exc:
            await self._record_managed_runner_error(context, exc)
            await self._dispatch_failed(
                context.run_id,
                node_id=context.node_id,
                lease_id=context.lease_id,
                execution_id=context.execution_id,
                lease_generation=context.lease_generation,
                reason=str(exc),
                error_class="invalid_execution_contract",
            )
            return
        if not await self._agent_dispatch_is_allowed(context.run_id):
            return
        if registry is not None:
            registry.reserve(context.run_id, context.execution_id, cancellation)
        try:
            if not await self._agent_dispatch_is_allowed(context.run_id):
                if registry is not None:
                    registry.release_reservation(context.execution_id, cancellation)
                return
            if context.node_kind in {"check", "join", "final_gate"}:
                task = asyncio.create_task(self._run_controller_node(context, cancellation))
            else:
                # A later paid/model-backed attempt must reproduce its latest
                # protected rejection before runner construction can have any
                # external effect.
                await self._require_decision_retry_preflight(context)
                runner = self._agent_factory.create_runner(context)
                close_capability = getattr(runner, "execution_close_capability", None)
                if (
                    not isinstance(runner, RunnerExecutionClosure)
                    or not isinstance(close_capability, RunnerExecutionCloseCapability)
                    or not close_capability.supported
                ):
                    raise InvalidExecutionContractError(
                        "selected graph runner does not implement staged execution closure"
                    )
                cancellation.runner_cancel = runner.cancel
                task = asyncio.create_task(
                    self._run_agent_serialized(context, runner, cancellation)
                )
        except (
            AgentConfigError,
            BoundaryValidationError,
            DecisionContractResolutionError,
            InvalidExecutionContractError,
        ) as exc:
            if registry is not None:
                registry.release_reservation(context.execution_id, cancellation)
            await self._dispatch_failed(
                context.run_id,
                node_id=context.node_id,
                lease_id=context.lease_id,
                execution_id=context.execution_id,
                lease_generation=context.lease_generation,
                reason=str(exc),
                error_class="invalid_execution_contract",
            )
            return
        except BaseException:
            if registry is not None:
                registry.release_reservation(context.execution_id, cancellation)
            raise
        task.add_done_callback(_consume_task_exception)
        if registry is not None:
            registry.register(context.execution_id, task, cancellation)

            def unregister(completed: asyncio.Task[None]) -> None:
                registry.unregister(context.execution_id, completed)

            task.add_done_callback(unregister)
        self._running[context.execution_id] = task

    async def _prepare_candidate_reads(self, context: GraphDispatchContext) -> GraphDispatchContext:
        projection = context.graph_projection
        applicability = resolve_decision_applicability(projection, context.node_id)
        if applicability is None or applicability.family != "verification_decision":
            try:
                selections = program_verifier_inspections(projection, context.node_id)
            except ValueError as error:
                raise InvalidExecutionContractError(str(error)) from error
        else:
            selections = resolve_verification_decision_context(
                projection, context.node_id
            ).candidate_inspections
        for selected in selections:
            if not any(
                entry["file_type"] == "file"
                and entry.get("unavailable_reason") == "content_byte_limit"
                for entry in selected["entries"]
            ):
                continue
            state = file_state_records_view(projection)[selected["file_state_record_id"]]
            inspection = candidate_inspection_from_file_state(state)
            if (
                inspection is None
                or self._managed_execution_override is False
                or not callable(self._session_factory)
            ):
                raise InvalidExecutionContractError(
                    f"required exact candidate checkout unavailable for {state.record_id!r}"
                )
            reads = await self._run_worktree_boundary(
                read_large_candidate_entries, context.worktree_path, inspection
            )
            return replace(context, candidate_reads=reads)
        return context

    async def _require_decision_retry_preflight(
        self,
        context: GraphDispatchContext,
    ) -> None:
        if not any(
            attempt.node_id == context.node_id
            and attempt.execution_id != context.execution_id
            and attempt.decision_answer_rejections
            for attempt in execution_attempts_view(context.graph_projection).values()
        ):
            return
        if task_unit_worker_candidate_view(context.graph_projection, context.node_id) is not None:
            applicability = resolve_decision_applicability(
                context.graph_projection, context.node_id
            )
            if applicability is None or not is_decision_family_name(applicability.family):
                # Fixed-routine unit builders record submission rejections in
                # the ledger without producing protected decision receipts.
                return
        with tempfile.TemporaryDirectory(prefix="orchestrator-decision-replay-") as temp_dir:
            engine = create_engine(Path(temp_dir) / "replay.db")
            try:
                await init_db(engine)
                await require_replayed_decision_receipt_before_retry(
                    projection=context.graph_projection,
                    node_id=context.node_id,
                    execution_id=context.execution_id,
                    artifact_store=self._artifact_store,
                    authorization_session_factory=self._session_factory,
                    isolated_session_factory=create_session_factory(engine),
                    run_id=context.run_id,
                    worktree_path=resolve_orchestrator_source_root(),
                    clock=FakeClock(),
                    id_gen=SequentialIdGenerator(),
                )
            finally:
                await engine.dispose()

    async def _agent_dispatch_is_allowed(self, run_id: str) -> bool:
        if self._agent_dispatch_admission is None:
            return True
        return await self._agent_dispatch_admission(run_id)

    async def _run_is_stopping_for_pause(self, run_id: str) -> bool:
        """Read durable pause intent without converting cancellation into retry."""
        from orchestrator.graph_runtime.lifecycle_acceptance import has_pending_graph_pause

        async with self._session_factory() as session:
            return await has_pending_graph_pause(session, run_id)

    def is_running(self, execution_id: str) -> bool:
        task = self._running.get(execution_id)
        if task is not None and not task.done():
            return True
        return self._process_registry is not None and self._process_registry.is_running(
            execution_id
        )

    def can_heartbeat(self, execution_id: str) -> bool:
        """Renew only while this runtime's runner call is in progress."""
        return execution_id in self._active_runner_calls and self.is_running(execution_id)

    async def wait_for_all(
        self,
        *,
        timeout_seconds: float | None = None,
        active_execution_ids: set[str] | None = None,
    ) -> None:
        self._prune_done()
        if active_execution_ids is None:
            tasks = list(self._running.values())
        else:
            tasks = [
                task
                for execution_id, task in self._running.items()
                if execution_id in active_execution_ids
            ]
        if tasks:
            # A graph-driver owner may be cancelled so liveness can transfer to
            # a replacement driver.  The runner tasks remain owned by the
            # injected process registry and must be quiesced there, where the
            # exact runner.cancel boundary is available; cancellation of this
            # waiter must not bypass that boundary.
            # asyncio.wait does not cancel its inputs when this waiter is
            # cancelled.  Wait on the owned tasks themselves: shield wrappers
            # can finish with an exception after a timed wait and otherwise
            # lose the original failure before the driver inspects it.
            await asyncio.wait(
                tasks,
                timeout=None if timeout_seconds is None else max(0.0, timeout_seconds),
            )
        self._prune_done()

    async def reconcile_execution_attempts(self, run_id: str) -> set[str]:
        """Recover restart state from canonical attempts, not process-local tasks.

        Returns execution ids covered by the managed protocol.  Callers retain
        the old ``agent_died`` fallback only for histories written before a
        baseline fact existed.
        """
        await self.reconcile_semantic_workspaces(run_id)
        async with self._session_factory() as session:
            projection, tail, graph_position = await GraphEventStore(
                session
            ).load_projection_with_tail(run_id)
        terminal = run_state(projection) in {"cancelled", "completed", "failed"}
        handled: set[str] = set()
        attempts = tuple(execution_attempts_view(projection).values())
        # A pending outbox row may have been redispatched on this executor by
        # ``recover()`` immediately before reconciliation.  Agent execution owns
        # ``_worktree_execution_lock`` for its full mutation boundary, so trying
        # to acquire that lock before recognizing our own task deadlocks lease
        # maintenance behind the slow runner.  Classify current-runtime owners
        # first; pre-restart owners exist only in the injected process registry
        # and still take the locked quiescence/recovery path below.
        for attempt in attempts:
            if attempt.state in {"finalized", "recovered"}:
                handled.add(attempt.execution_id)
                continue
            local_task = self._running.get(attempt.execution_id)
            if local_task is not None and not local_task.done():
                handled.add(attempt.execution_id)
                continue
            if attempt.state == "recovery_requested":
                # A recovery request is durable even when its outbox delivery
                # failed.  Do not declare its lease reconciled and let the
                # driver schedule until the previous writer is proven gone.
                # This inspection precedes the worktree lock: a shared local
                # owner may still need that lock while unwinding cancellation.
                await self._ensure_previous_writer_gone(run_id, attempt.execution_id)
        attempts_requiring_recovery = tuple(
            attempt for attempt in attempts if attempt.execution_id not in handled
        )
        if not attempts_requiring_recovery:
            return handled
        for attempt in attempts_requiring_recovery:
            if attempt.state in {"completion_witnessed", "recovery_requested"}:
                context = await self._reattached_execution_context(run_id, attempt)
                await self._ensure_previous_writer_gone(run_id, attempt.execution_id)
                async with self._owned_worktree_execution(context, ExecutionCancellation()):
                    if attempt.state == "recovery_requested":
                        # The owner-exit fence completes the exact outbox
                        # recovery before another execution can enter.
                        pass
                    else:
                        try:
                            await self._ensure_previous_writer_gone(run_id, attempt.execution_id)
                            await self._completion.finalize_runner_execution(
                                context, worktree_lock_held=True
                            )
                        except (
                            ArtifactIntegrityError,
                            ArtifactNotFoundError,
                            GitError,
                            WorktreeError,
                            ValueError,
                        ) as exc:
                            await self._completion.request_runner_recovery(
                                context,
                                _recovery_reason_for_finalization_error(exc),
                                error_detail=f"witnessed finalization validation failed: {exc}",
                                worktree_lock_held=True,
                            )
                handled.add(attempt.execution_id)
                continue
            await self._ensure_previous_writer_gone(run_id, attempt.execution_id)
            lease = leases_view(projection).get(attempt.lease_id)
            node_kind = node_kinds_view(projection).get(attempt.node_id, "worker")
            node_role = node_roles_view(projection).get(attempt.node_id, "")
            max_attempts = project_node_max_attempts(projection).get(attempt.node_id)
            context = GraphDispatchContext(
                run_id=run_id,
                node_id=attempt.node_id,
                node_kind=node_kind,
                node_role=node_role,
                node_payload=({"max_attempts": max_attempts} if max_attempts is not None else {}),
                requirements=[],
                worktree_path=self._worktree_path,
                lease_id=attempt.lease_id,
                lease_generation=attempt.lease_generation,
                execution_id=attempt.execution_id,
                base_snapshot_id=(lease.base_snapshot_id if lease is not None else None)
                or "recovered",
                dispatch_event_id=f"reconcile:{attempt.execution_id}",
                cache_authority_hash=cache_authority_binding(projection).hash,
                graph_projection=projection,
                graph_events=list(tail),
                graph_position=graph_position,
            )
            async with self._owned_worktree_execution(context, ExecutionCancellation()):
                # Staging proves only that on_submit ran. The previous exact
                # owner must be gone and its recovery finished before reuse.
                decision_v1_recovery = not decision_recovery_uses_legacy_contract(
                    projection,
                    attempt.node_id,
                )
                await self._completion.request_runner_recovery(
                    context,
                    "cancelled" if terminal else "runner_died",
                    retry_after_recovery=not terminal and not decision_v1_recovery,
                    worktree_lock_held=True,
                )
            handled.add(attempt.execution_id)
        return handled

    async def request_run_quiescence_recovery(
        self,
        run_id: str,
        reason: str,
        retry_after_recovery: bool,
    ) -> None:
        """Settle active and cancelled managed executions before lifecycle quiescence."""
        projection = await self._controller.read_projection(run_id)
        attempts = execution_attempts_view(projection)
        owned_leases = tuple(
            lease
            for lease in leases_view(projection).values()
            if lease.state == "active"
            or (
                lease.state == "revoked"
                and run_state(projection) in {"cancelling", "cancelled"}
                and node_states_view(projection).get(lease.node_id or "") == "cancelled"
                and lease.execution_id in attempts
            )
        )
        attempted_execution_ids: set[str] = set()
        for lease in owned_leases:
            execution_id = lease.execution_id
            if not isinstance(execution_id, str):
                continue
            attempt = attempts.get(execution_id)
            if attempt is None:
                continue
            attempted_execution_ids.add(execution_id)
            if lease.state == "revoked" and attempt.state not in {"recovered", "finalized"}:
                if (
                    attempt.lease_id != lease.lease_id
                    or attempt.node_id != lease.node_id
                    or attempt.lease_generation != lease.generation
                ):
                    raise WorktreeSettlementError("cancelled quiescence has conflicting identity")
                await self._ensure_previous_writer_gone(
                    run_id, execution_id, require_durable_previous=True
                )
            if attempt.state == "recovery_requested":
                context = await self._reattached_execution_context(run_id, attempt)
                await self._ensure_previous_writer_gone(run_id, execution_id)
                async with self._owned_worktree_execution(context, ExecutionCancellation()):
                    pass
                continue
            if attempt.state not in {
                "baseline_captured",
                "submission_staged",
                "completion_witnessed",
            }:
                continue
            context = await self._reattached_execution_context(run_id, attempt)
            if retry_after_recovery and await self._run_is_stopping_for_pause(run_id):
                checkpoint_reason = (
                    "awaiting_user_input" if reason == "awaiting_user_input" else "operator_pause"
                )
                if await self._checkpoint_builder(
                    context, checkpoint_reason, reason, worktree_lock_held=False
                ):
                    continue
            async with self._owned_worktree_execution(context, ExecutionCancellation()):
                await self._completion.request_runner_recovery(
                    context,
                    "cancelled",
                    error_detail=f"manual lifecycle quiescence: {reason}"[:1_000],
                    retry_after_recovery=retry_after_recovery,
                    worktree_lock_held=True,
                )

        projection = await self._controller.read_projection(run_id)
        for lease in tuple(leases_view(projection).values()):
            cancelled_revoked = (
                lease.state == "revoked"
                and run_state(projection) in {"cancelling", "cancelled"}
                and node_states_view(projection).get(lease.node_id or "") == "cancelled"
            )
            if (
                lease.state != "active" and not cancelled_revoked
            ) or lease.execution_id in attempted_execution_ids:
                continue
            if lease.node_id is None or lease.execution_id is None or lease.generation is None:
                raise ProcessQuiescenceError("unstarted lease has incomplete dispatch identity")
            intent = await agent_dispatch_outbox_item(
                self._session_factory,
                run_id=run_id,
                node_id=lease.node_id,
                lease_id=lease.lease_id,
                execution_id=lease.execution_id,
                generation=lease.generation,
            )
            never_claimed = (
                (node_states_view(projection).get(lease.node_id) == "leased" or cancelled_revoked)
                and intent is not None
                and intent.status == "pending"
                and intent.attempts == 0
            )
            if not never_claimed:
                # A missing managed baseline is not evidence that dispatch or
                # its process stopped. The lifecycle signal stays retryable.
                await self._ensure_previous_writer_gone(
                    run_id, lease.execution_id, require_durable_previous=True
                )
            if cancelled_revoked:
                # The cancel command already revoked this lease; proving a
                # never-started or stopped owner is the remaining obligation.
                continue
            payload: dict[str, object] = {
                "lease_id": lease.lease_id,
                "execution_id": lease.execution_id,
                "reason": "manual_lifecycle_quiescence",
            }
            await self._handle_command_retry_stale(
                run_id,
                await self._current_position(run_id),
                "agent_died",
                payload,
            )

    async def _reattached_execution_context(
        self, run_id: str, attempt: Any
    ) -> GraphDispatchContext:
        """Rebuild the durable identity needed to complete a surviving runner."""
        async with self._session_factory() as session:
            projection, events, graph_position = await GraphEventStore(
                session
            ).load_projection_with_tail(run_id)
        node_payload = _node_payload(events, attempt.node_id, projection=projection)
        lease = leases_view(projection).get(attempt.lease_id)
        return GraphDispatchContext(
            run_id=run_id,
            node_id=attempt.node_id,
            node_kind=str(node_payload.get("kind", "worker")),
            node_role=_node_role(str(node_payload.get("kind", "worker")), node_payload),
            node_payload=node_payload,
            requirements=_requirements_for_node(projection, attempt.node_id, events),
            worktree_path=self._worktree_path,
            lease_id=attempt.lease_id,
            lease_generation=attempt.lease_generation,
            execution_id=attempt.execution_id,
            base_snapshot_id=(lease.base_snapshot_id if lease is not None else None)
            or attempt.lease_base_snapshot_id
            or "recovered",
            dispatch_event_id=f"reconcile:{attempt.execution_id}",
            cache_authority_hash=cache_authority_binding(projection).hash,
            graph_projection=projection,
            graph_events=list(events),
            graph_position=graph_position,
        )

    def cancel_all(self) -> None:
        for task in self._running.values():
            task.cancel()

    def _prune_done(self) -> None:
        for execution_id, task in list(self._running.items()):
            if task.done():
                if not task.cancelled():
                    error = task.exception()
                    if error is not None:
                        # Keep failed tasks visible on repeated wait/drain
                        # attempts. The driver must not infer an orphan from a
                        # failed managed execution or discard its diagnostic.
                        raise error
                self._running.pop(execution_id, None)

    @asynccontextmanager
    async def _owned_worktree_execution(
        self, context: GraphDispatchContext, cancellation: ExecutionCancellation
    ) -> AsyncIterator[None]:
        """Settle an unstarted lease even if cancellation wins lock admission."""
        checkout_owner = AsyncExitStack()
        try:
            await self._worktree_execution_lock.acquire()
            try:
                await checkout_owner.enter_async_context(
                    self._worktree_mutations.hold(context.worktree_path)
                )
            except BaseException:
                self._worktree_execution_lock.release()
                raise
        except asyncio.CancelledError:
            if self._managed_execution_override is False:
                await self._settle_pre_agent_cancellation(
                    context, cancellation, baseline_recorded=False
                )
            else:
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._settle_cancelled_checkout_waiter(context, cancellation),
                )
            raise
        retain_lock = False
        original_error: BaseException | None = None
        try:
            try:
                yield
            except BaseException as exc:
                original_error = exc
            if self._managed_execution_override is False:
                if original_error is not None:
                    raise original_error
                return
            if original_error is not None and not isinstance(
                original_error, (Exception, asyncio.CancelledError)
            ):
                # A crash barrier uses a BaseException to model a killed
                # process. It cannot write recovery or diagnostics after the
                # crash; keep this simulated runtime fenced and preserve it.
                retain_lock = True
                raise original_error
            try:
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._finish_owned_pending_recovery(
                        context,
                        retain_unsettled=isinstance(original_error, Exception),
                    ),
                )
                if isinstance(original_error, WorktreeSettlementError):
                    raise original_error
            except WorktreeSettlementError as exc:
                # A failed task stays in the process registry. Retain the
                # checkout as well while its prior state is unprovable.
                retain_lock = True
                logger.error(
                    "Worktree settlement remains owned for run=%s execution=%s: %s",
                    context.run_id,
                    context.execution_id,
                    exc,
                )
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._record_managed_runner_error_with_retry(
                        context, original_error if isinstance(original_error, Exception) else exc
                    ),
                    propagate_cancellation=False,
                )
                if isinstance(original_error, Exception) and original_error is not exc:
                    raise original_error from exc
                raise
            except BaseException as exc:
                if not isinstance(exc, (Exception, asyncio.CancelledError)):
                    # An abrupt-crash probe can also fire during restoration.
                    # It cannot write a diagnostic or let a live sibling use
                    # this executor's checkout after that simulated death.
                    retain_lock = True
                raise
            if original_error is not None:
                raise original_error
        finally:
            await checkout_owner.aclose()
            if not retain_lock:
                self._worktree_execution_lock.release()

    async def _run_agent_serialized(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        cancellation: ExecutionCancellation | None = None,
    ) -> None:
        """Serialize a shared-worktree execution from baseline through submit.

        File-state attribution cannot safely distinguish concurrent processes in
        one worktree. The injected lock makes ownership deterministic without
        process-global coordination: each worker sees a stable baseline and its
        post-submit capture before the next worker starts.
        """
        cancellation = cancellation or ExecutionCancellation(runner_cancel=runner.cancel)
        async with self._owned_worktree_execution(context, cancellation):
            if context.dispatch_outbox_id is not None:
                current = await self._controller.read_projection(context.run_id)
                lease = leases_view(current).get(context.lease_id)
                if lease is None or lease.state != "active":
                    return
            policy = _authority_file_state_policy(context)
            cache_policy = _authority_cache_policy(context)
            try:
                if (
                    self._managed_execution_override is not False
                    and context.node_kind == "verifier"
                    and context.node_payload.get("semantic_stage") == "final_audit"
                ):
                    projection = await self._controller.read_projection(context.run_id)
                    accepted_state = _final_audit_source_state(context, projection)
                    await self._run_worktree_boundary(
                        _verify_final_audit_source,
                        context.worktree_path,
                        accepted_state,
                        policy,
                        cache_policy,
                        lock_held=True,
                    )
                file_state_baseline: WorktreeFileStateBaseline = await self._run_worktree_boundary(
                    capture_worktree_file_state_baseline,
                    context.worktree_path,
                    policy,
                    lock_held=True,
                )
                accepted = accepted_trees(context.graph_projection, context.execution_id)
                baseline = await self._run_worktree_boundary(
                    _capture_runner_boundary,
                    context.worktree_path,
                    policy,
                    cache_policy,
                    "baseline",
                    snapshot_id=_managed_snapshot_id("baseline", context.execution_id),
                    observed_status=file_state_baseline.status,
                    accepted=accepted,
                    snapshot_indexes=self._snapshot_indexes,
                    lock_held=True,
                )
                self._file_state_baselines[context.execution_id] = replace(
                    file_state_baseline,
                    accepted=replace(
                        accepted,
                        baseline=baseline.snapshot.tree_sha,
                        listed=tuple(
                            RunnerBoundaryEntry.model_validate(entry) for entry in baseline.entries
                        ),
                    ),
                )
            except asyncio.CancelledError:
                try:
                    await self._settle_pre_agent_cancellation(
                        context, cancellation, baseline_recorded=False
                    )
                finally:
                    self._file_state_baselines.pop(context.execution_id, None)
                raise
            except (FinalAuditSnapshotDriftError, FinalAuditSnapshotUnavailableError) as exc:
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._settle_final_audit_source_failure(context, exc),
                )
                return
            except (
                CacheScanBudgetExceededError,
                CompromisedFileStateError,
                SnapshotPathLimitError,
            ) as exc:
                # No baseline ref is owned until the boundary event is durable,
                # so standard lease failure is the only safe path here.
                self._file_state_baselines.pop(context.execution_id, None)
                await self._agent_died(context, str(exc))
                return
            read_only_workspace = None
            semantic_ownership = None
            if self._managed_execution_override is not False and callable(self._session_factory):
                preparation_recovery_started = False
                try:
                    # The baseline is durable before any gate or runner starts.
                    # This marker lets a replacement distinguish a genuinely
                    # pre-start crash from old histories that lost observations.
                    await self._record_runner_preparation_durable(context, baseline, runner)
                    await self._run_worktree_boundary(
                        publish_snapshot,
                        context.worktree_path,
                        baseline.snapshot,
                        lock_held=True,
                    )
                    await self._crash_barrier.wait_if_armed(
                        run_id=context.run_id,
                        execution_id=context.execution_id,
                        point="pre_stage",
                        observation=_crash_barrier_observation(
                            context,
                            point="pre_stage",
                            attempt_state="baseline_captured",
                        ),
                    )
                    requires_gate = _requires_submission_quality_gate(context)
                    if (
                        requires_gate
                        or context.candidate_reads is not None
                        or _read_only_repository(context)
                    ):
                        try:
                            checkout_source = context.candidate_reads
                            if checkout_source is None and not requires_gate:
                                checkout_source = baseline.snapshot
                            if checkout_source is None:
                                gate_baseline = await self._ensure_submission_gate_baseline(
                                    context, baseline
                                )
                                if gate_baseline.host_validation_command is not None:
                                    context = replace(
                                        context,
                                        host_validation_command=gate_baseline.host_validation_command,
                                    )
                                    # The host command changes the worker's instructions.
                                    # Freeze that last render with its own receipt.
                                    prompt, summary = _prompts.prepare_runner_prompt(context)
                                    prepared = self._execution_context(
                                        context, rendered_prompt=prompt
                                    )
                                    context = replace(
                                        context,
                                        prepared_execution_json=prepared.model_dump_json(),
                                        prepared_prompt_summary_json=json.dumps(summary),
                                    )
                                applicability = resolve_submission_gate_applicability(
                                    context.node_payload,
                                    node_id=context.node_id,
                                    graph_projection=context.graph_projection,
                                )
                                if not applicability.execute_commands:
                                    checkout_source = baseline.snapshot
                            if checkout_source is not None:
                                semantic_ownership = SemanticWorkspaceOwnership(
                                    self._session_factory,
                                    run_id=context.run_id,
                                    node_id=context.node_id,
                                    execution_id=context.execution_id,
                                    lease_id=context.lease_id,
                                    lease_generation=context.lease_generation,
                                    now=self._utcnow,
                                )
                                read_only_workspace = await prepare_read_only_execution_workspace(
                                    source_worktree=context.worktree_path,
                                    snapshot_commit_sha=checkout_source.commit_sha,
                                    snapshot_tree_sha=checkout_source.tree_sha,
                                    ownership=semantic_ownership,
                                )
                        except InvalidExecutionContractError as exc:
                            preparation_recovery_started = True
                            try:
                                await self._invalid_execution_contract(
                                    context, str(exc), cancellation=cancellation
                                )
                            finally:
                                self._file_state_baselines.pop(context.execution_id, None)
                            return
                        except SubmissionQualityGateError as exc:
                            # The gate reports failure only after its commands
                            # settle. Recover the baseline while retaining its owner.
                            preparation_recovery_started = True
                            gate_error = exc

                            async def recover_baseline_error() -> None:
                                await self._record_managed_runner_error_with_retry(
                                    context, gate_error
                                )
                                await self._completion.request_runner_recovery(
                                    context,
                                    "validation_environment_blocked",
                                    error_detail=str(gate_error),
                                    worktree_lock_held=True,
                                )

                            try:
                                await self._join_recovery_cleanup(
                                    context.execution_id, cancellation, recover_baseline_error()
                                )
                            finally:
                                self._file_state_baselines.pop(context.execution_id, None)
                            return
                except asyncio.CancelledError:
                    if not preparation_recovery_started:
                        try:
                            await self._settle_pre_agent_cancellation(
                                context, cancellation, baseline_recorded=True
                            )
                        finally:
                            self._file_state_baselines.pop(context.execution_id, None)
                    raise
            try:
                await self._run_agent_with_budget(
                    context,
                    runner,
                    cancellation,
                    runner_worktree_path=(
                        str(read_only_workspace.checkout)
                        if read_only_workspace is not None
                        else None
                    ),
                )
            finally:
                try:
                    if read_only_workspace is not None:
                        await cleanup_read_only_execution_workspace(
                            source_worktree=context.worktree_path,
                            workspace=read_only_workspace,
                            ownership=semantic_ownership,
                        )
                finally:
                    self._file_state_baselines.pop(context.execution_id, None)
                settlement = cancellation.resource_settlement
                if settlement is not None and self._managed_execution_override is not False:
                    # Cleanup is never abandoned for a deadline. Latch a late
                    # whole-turn stop before another model may use this tree.
                    budget_reason = None
                    async with self._session_factory() as budget_session:
                        try:
                            budget = await read_execution_budget_state(
                                budget_session,
                                context.run_id,
                                execution_id=context.execution_id,
                                node_id=context.node_id,
                                now=self._utcnow(),
                            )
                            if budget is not None and budget.exhausted_reason is None:
                                budget_reason = budget.block_reason(now=self._utcnow())
                        except GraphExecutionBudgetExhaustedError as exc:
                            budget_reason = str(exc)
                    if budget_reason is not None:
                        await self._record_managed_runner_error(
                            context, GraphExecutionBudgetExhaustedError(budget_reason)
                        )
                    identity = None
                    if settlement.reported_roots:
                        last_root = settlement.reported_roots[-1]
                        identity = RunnerProcessIdentity(
                            last_root.pid,
                            last_root.process_create_time,
                            last_root.command_sha256,
                        )
                    await self._record_runner_runtime_observation(
                        context,
                        runner_type=runner.info.agent_runner_type.value,
                        capability_mode=runner.info.runtime_observation.mode,
                        identity=identity,
                        state=(
                            "exited"
                            if identity is not None
                            else "non_process_exited"
                            if runner.info.runtime_observation.mode == "non_process_owning"
                            else "unreported"
                            if runner.info.runtime_observation.mode == "host_process"
                            else "unsupported"
                        ),
                        reason="adapter, cancellation, reported roots and physical workspace cleanup joined",
                        resource_settlement=settlement,
                    )

    async def _run_agent_with_budget(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        cancellation: ExecutionCancellation | None,
        *,
        runner_worktree_path: str | None,
    ) -> None:
        """Keep the existing owner through the entire durable execution turn."""
        if self._managed_execution_override is False or not callable(self._session_factory):
            await self._run_agent(
                context, runner, cancellation, runner_worktree_path=runner_worktree_path
            )
            return
        cancellation = cancellation or ExecutionCancellation(runner_cancel=runner.cancel)
        try:
            async with self._session_factory() as session:
                budget = await read_execution_budget_state(
                    session,
                    context.run_id,
                    execution_id=context.execution_id,
                    node_id=context.node_id,
                    now=self._utcnow(),
                )
        except asyncio.CancelledError:
            await self._settle_pre_agent_cancellation(context, cancellation, baseline_recorded=True)
            raise
        deadline = budget.deadline_at() if budget is not None else None
        owner = asyncio.current_task()
        stopped = asyncio.Event()

        async def deadline_watchdog() -> None:
            if deadline is None:
                return
            monotonic_deadline = self._monotonic() + max(
                0, (deadline - self._utcnow()).total_seconds()
            )
            while not stopped.is_set():
                remaining = min(
                    (deadline - self._utcnow()).total_seconds(),
                    monotonic_deadline - self._monotonic(),
                )
                if remaining <= 0:
                    reason = f"graph_execution_budget_exhausted: deadline {deadline.isoformat()}"
                    cancellation.budget_exhaustion_reason = reason
                    if cancellation.runner_cancel_task is None:
                        cancellation.runner_cancel_task = asyncio.ensure_future(runner.cancel())
                    if owner is not None:
                        owner.cancel()
                    # Physical stop cannot wait behind telemetry or SQLite's
                    # writer. The owner joins this evidence task before release.
                    await self._record_managed_runner_error(
                        context, GraphExecutionBudgetExhaustedError(reason)
                    )
                    return
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=min(1.0, remaining))
                except TimeoutError:
                    continue

        watchdog = asyncio.create_task(deadline_watchdog())
        try:
            await self._run_agent(
                context, runner, cancellation, runner_worktree_path=runner_worktree_path
            )
        except asyncio.CancelledError:
            if cancellation.budget_exhaustion_reason is None:
                raise
        finally:
            stopped.set()
            await join_tasks_through_cancellation((watchdog,))

    async def _run_check_serialized(
        self, context: GraphDispatchContext, cancellation: ExecutionCancellation | None = None
    ) -> None:
        """Serialize check snapshot/worktree setup with worker mutations."""
        await self._worktree_execution_lock.acquire()
        retain_lock = False
        try:
            async with self._worktree_mutations.hold(context.worktree_path):
                ownership = None
                if context.dispatch_outbox_id is not None:
                    projection = await self._controller.read_projection(context.run_id)
                    lease = leases_view(projection).get(context.lease_id)
                    if lease is None or lease.state != "active":
                        return
                    if (lease.node_id, lease.execution_id, lease.generation) != (
                        context.node_id,
                        context.execution_id,
                        context.lease_generation,
                    ):
                        raise WorktreeSettlementError(
                            "check dispatch conflicts with its current lease"
                        )
                    ownership = CheckWorkspaceOwnership(
                        self._session_factory,
                        run_id=context.run_id,
                        node_id=context.node_id,
                        execution_id=context.execution_id,
                        lease_id=context.lease_id,
                        lease_generation=context.lease_generation,
                        now=self._utcnow,
                    )
                await self._run_check(context, ownership=ownership)
        except WorktreeSettlementError as exc:
            # The exception identifies a checkout whose physical ownership is
            # unresolved. Keep both its lock and execution owner visible while
            # persisting the reason, including through repeated cancellation.
            retain_lock = True
            self._retained_check_execution = context.execution_id
            logger.error("Check execution %s retained its worktree: %s", context.execution_id, exc)
            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                self._record_managed_runner_error_with_retry(context, exc),
                propagate_cancellation=False,
            )
            raise
        finally:
            if not retain_lock:
                self._worktree_execution_lock.release()

    async def _run_controller_node(
        self, context: GraphDispatchContext, cancellation: ExecutionCancellation
    ) -> None:
        """Settle the exact lease after a cancelled controller-owned task drains."""
        try:
            if context.node_kind == "check":
                await self._run_check_serialized(context, cancellation)
            elif context.node_kind == "join":
                await self._run_join(context)
            else:
                await self._run_final_gate(context)
        except asyncio.CancelledError:
            # A check's cancellation drains its process group and private
            # checkout before reaching here. A queued redelivery still needs
            # proof that an earlier owner did not survive.
            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                self._settle_cancelled_checkout_waiter(context, cancellation),
            )
            raise

    async def _run_agent(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        cancellation: ExecutionCancellation | None = None,
        *,
        runner_worktree_path: str | None = None,
    ) -> None:
        # Direct callers retain the synchronous, non-managed callback contract.
        # Production dispatch always installs the baseline before entering here.
        managed = (
            callable(getattr(self, "_session_factory", None))
            and context.execution_id in getattr(self, "_file_state_baselines", {})
            if self._managed_execution_override is None
            else self._managed_execution_override
        )
        session = _AgentExecutionSession(
            context=context,
            runner=runner,
            managed=managed,
            execution_task=asyncio.current_task(),
            request_clarification=self._request_graph_clarification,
            on_agent_output=self._on_agent_output,
            admission_check=(
                (lambda operation: self._require_execution_admission(context, operation))
                if managed
                else None
            ),
            submit_graph_patch_handler=lambda patch: self._submit_graph_patch_callback(
                context, patch, managed=managed
            ),
            rejection_limit_reached=self._reliable_plan_rejection_limit_reached,
        )
        reliable_plan_planner = is_reliable_plan_planner(
            node_kind=context.node_kind, node_payload=context.node_payload
        )
        dispatch_applicability = resolve_decision_applicability(
            context.graph_projection, context.node_id
        )
        decision_v1_submission_execution = (
            dispatch_applicability is not None
            and is_decision_family_name(dispatch_applicability.family)
        )
        decision_submission_orchestrator = DecisionSubmissionOrchestrator(
            _DecisionSubmissionRuntimeAdapter(
                worktree_execution_lock=self._worktree_execution_lock,
                file_state_baselines=self._file_state_baselines,
                snapshot_indexes=self._snapshot_indexes,
                controller=self._controller,
                artifact_store=self._artifact_store,
                session_factory=self._session_factory,
                crash_barrier=self._crash_barrier,
                read_acknowledgement=self._read_submission_acknowledgement,
                resolve_staged_payload=self._completion.resolve_staged_payload,
                worktree_boundary=self._run_worktree_boundary,
                load_gate_baseline=self._load_submission_gate_baseline,
                persist_gate_failure=self._persist_submission_gate_failure,
                persist_gate_audit=self._persist_submission_gate_audit,
                gate_ownership=self._gate_ownership,
                command_handler=self._handle_command_retry_stale,
                position_reader=self._current_position,
            )
        )
        general_submission_runtime = self._general_submission_runtime(
            submit_override=self._general_submission_override,
        )
        general_submission_orchestrator = GeneralSubmissionOrchestrator(general_submission_runtime)
        execution_submission_coordinator = ExecutionSubmissionCoordinator(
            general_submission_runtime,
            decision_submission_orchestrator,
            general_submission_orchestrator,
        )
        try:
            await self._acknowledge_start(context)
            await self._record_start_heartbeat(context)
            if managed and await self._reliable_plan_rejection_limit_reached(context):
                session.planner_rejection_limit_exhausted = True
                await self._completion.request_runner_recovery(
                    context,
                    "invalid_planner_proposal",
                    error_detail="proposal_rejection_limit_exhausted",
                    retry_after_recovery=False,
                    worktree_lock_held=True,
                )
                return

            async def submit_handler(
                submit_args: dict[str, Any] | SubmissionInvocation | None = None,
            ) -> SubmissionAcknowledgement:
                try:
                    if managed:
                        if (
                            cancellation is not None
                            and cancellation.budget_exhaustion_reason is not None
                        ):
                            raise GraphExecutionBudgetExhaustedError(
                                cancellation.budget_exhaustion_reason
                            )
                        await self._require_execution_budget(context, submission=submit_args)
                    return await execution_submission_coordinator.submit(
                        context, session, runner, submit_args, managed=managed
                    )
                except CompromisedFileStateError:
                    session.file_state_rejected = True
                    raise

            session.submit_handler = submit_handler

            can_submit_patch = _can_submit_graph_patch(context)
            is_verifier = context.node_kind == "verifier"
            execution_context = self._execution_context(
                context,
                graph_patch_callback=(session.on_submit_graph_patch if can_submit_patch else None),
                clarification_callback=session.on_request_clarification,
                working_dir=runner_worktree_path,
            )
            execution_budget = None
            if managed:
                async with self._session_factory() as policy_session:
                    execution_budget = await read_execution_budget_state(
                        policy_session,
                        context.run_id,
                        execution_id=context.execution_id,
                        node_id=context.node_id,
                        now=self._utcnow(),
                    )
            if (
                execution_budget is not None
                and execution_budget.policy.max_executions_per_node is not None
            ):
                model_starts = 0

                async def before_model_start() -> None:
                    nonlocal model_starts
                    await self._require_execution_budget(context)
                    if model_starts >= 1:
                        error = GraphExecutionBudgetExhaustedError(
                            "graph_execution_budget_exhausted: execution already started its model turn"
                        )
                        await self._record_managed_runner_error(context, error)
                        raise error
                    model_starts += 1

                execution_context.before_model_start = before_model_start
            if managed:
                execution_context.require_process_identity = (
                    runner.info.runtime_observation.mode == "host_process"
                    or (
                        execution_budget is not None
                        and execution_budget.policy.max_execution_wall_seconds is not None
                    )
                )
            needs_typed_submit = (
                execution_context.submission_contract is not None
                and execution_context.submission_contract.requires_arguments
            )
            async with AsyncExitStack() as lifetime:
                if self._graph_mcp_registry is not None and (
                    can_submit_patch
                    or is_verifier
                    or needs_typed_submit
                    or execution_context.clarification_callback is not None
                ):
                    from orchestrator.graph_runtime.graph_mcp_tools import build_graph_mcp_server

                    info = runner.info
                    codex_cli = (
                        info.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
                        and Path(info.name).name == "codex"
                    )
                    token = secrets.token_urlsafe(24)
                    graph_mcp_server = build_graph_mcp_server(
                        session.on_submit_graph_patch,
                        session.on_grade if is_verifier else None,
                        allowed_tools=execution_context.available_tools or (),
                        required_tools=execution_context.required_tools,
                        on_submit=session.on_submit,
                        submission_contract=execution_context.submission_contract,
                        submission_invocation_factory=(
                            session.next_submission_invocation if managed else None
                        ),
                        on_request_clarification=execution_context.clarification_callback,
                    )
                    path, bearer = await lifetime.enter_async_context(
                        self._graph_mcp_registry.serve(
                            token, graph_mcp_server, streamable_http=codex_cli
                        )
                    )
                    execution_context.graph_mcp_url = f"{self._base_url}{path}"
                    if codex_cli:
                        execution_context.auth_token = bearer
                        session.transport_channel = "codex_cli_graph_mcp"
                        session.graph_mcp_session_id = hashlib.sha256(
                            token.encode("ascii")
                        ).hexdigest()
                    else:
                        session.transport_channel = "claude_graph_mcp"
                        session.graph_mcp_session_id = token
                lifetime.callback(session.close)
                started = self._monotonic()
                usage_recorded = False

                async def on_usage_finalized(observed: ExecutionResult) -> None:
                    nonlocal usage_recorded
                    if usage_recorded:
                        return
                    await self._record_agent_result_usage(context, observed, started=started)
                    usage_recorded = True

                execution_context.on_usage_finalized = on_usage_finalized
                if (
                    can_submit_patch
                    and getattr(runner, "reports_tool_response_delivery", False) is True
                ):
                    session.reports_tool_response_delivery = True
                    execution_context.on_tool_response_sent = session.on_tool_response_sent
                if cancellation is not None:
                    cancellation.runner_call_active = True
                self._active_runner_calls.add(context.execution_id)
                try:
                    result = await self._execute_runner_for_agent_dispatch(
                        context,
                        runner,
                        execution_context,
                        session.on_checklist_update,
                        session.on_submit,
                        on_output=session.on_output,
                        on_grade=session.on_grade if is_verifier else None,
                        managed=managed,
                        clarification_requested=session.clarification_requested,
                        cancellation=cancellation,
                    )
                finally:
                    self._active_runner_calls.discard(context.execution_id)
                    if cancellation is not None:
                        cancellation.runner_call_active = False

            if session.file_state_rejected:
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._completion.request_runner_recovery(
                        context,
                        "runner_died",
                        error_detail="runner file-state boundary rejected",
                        publish_snapshot_ref=False,
                        worktree_lock_held=True,
                    ),
                    propagate_cancellation=False,
                )
                return
            if session.clarification_requested.is_set():

                async def settle_clarification() -> None:
                    if not managed or not await self._checkpoint_builder(
                        context, "awaiting_user_input", "Waiting for the clarification response."
                    ):
                        await self._completion.request_runner_recovery(
                            context,
                            "cancelled",
                            error_detail="awaiting_user_input",
                            retry_after_recovery=True,
                            worktree_lock_held=True,
                        )

                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    settle_clarification(),
                    propagate_cancellation=False,
                )
                return
            if result is None:
                return
            await self._handle_agent_result(
                context,
                session,
                result,
                started=started,
                usage_recorded=usage_recorded,
                managed=managed,
                reliable_plan_planner=reliable_plan_planner,
                decision_v1_submission_execution=decision_v1_submission_execution,
                cancellation=cancellation,
            )
        except asyncio.CancelledError:
            # Cancellation must never leave a mutable shared worktree attributed
            # to a live lease.  Shield the durable cleanup intent, then preserve
            # cancellation for the driver.
            if cancellation is not None and cancellation.runner_cancel_task is not None:
                await join_tasks_through_cancellation((cancellation.runner_cancel_task,))
                if (
                    cancellation.runner_cancel_task.cancelled()
                    or cancellation.runner_cancel_task.exception() is not None
                ):
                    raise ProcessQuiescenceError("runner cancellation did not confirm quiescence")
            if (
                managed
                and cancellation is not None
                and cancellation.runner_returned_success is not None
                and not session.submitted_callback
                and session.latest_submission_rejection is not None
            ):
                # The runner has returned, but cancellation may arrive while
                # its exit observation waits on SQLite. Its accepted rejection
                # is still the authoritative recovery disposition.
                await self._join_recovery_cleanup(
                    context.execution_id,
                    cancellation,
                    self._recover_after_submission_rejection(
                        context,
                        session,
                        decision_v1_submission_execution=decision_v1_submission_execution,
                        runner_returned_cleanly=cancellation.runner_returned_success,
                    ),
                )
                raise
            if managed:
                reason: Literal["runner_died", "cancelled", "invalid_planner_proposal"] = (
                    "invalid_planner_proposal"
                    if session.planner_rejection_limit_exhausted
                    else (
                        "runner_died"
                        if cancellation is not None and cancellation.runner_loss
                        else "cancelled"
                    )
                )
                stopping_for_pause = (
                    reason == "cancelled" and await self._run_is_stopping_for_pause(context.run_id)
                )
                if decision_v1_submission_execution or session.planner_rejection_limit_exhausted:
                    retry_after_recovery = False
                else:
                    retry_after_recovery = (
                        cancellation.retry_after_recovery if cancellation is not None else False
                    ) or stopping_for_pause

                async def settle_stopped_execution() -> None:
                    clarification = session.clarification_requested.is_set()
                    if stopping_for_pause and await self._checkpoint_builder(
                        context,
                        "awaiting_user_input" if clarification else "operator_pause",
                        (
                            "Waiting for the clarification response."
                            if clarification
                            else "Paused by the operator."
                        ),
                    ):
                        return
                    await self._completion.request_runner_recovery(
                        context,
                        reason,
                        error_detail=(
                            "proposal_rejection_limit_exhausted"
                            if session.planner_rejection_limit_exhausted
                            else None
                        ),
                        retry_after_recovery=retry_after_recovery,
                        worktree_lock_held=True,
                    )

                cleanup_task = asyncio.create_task(settle_stopped_execution())
                self._recovery_cleanup_tasks[context.execution_id] = cleanup_task
                if cancellation is not None:
                    cancellation.recovery_cleanup_task = cleanup_task
                try:
                    # The runner call has unwound. Keep its owner alive until
                    # this exact delegated cleanup finishes, even if another
                    # cancellation reaches the owner during recovery capture.
                    while not cleanup_task.done():
                        try:
                            await asyncio.shield(cleanup_task)
                        except asyncio.CancelledError:
                            continue
                    cleanup_task.result()
                finally:
                    if cancellation is not None:
                        cancellation.recovery_cleanup_task = None
                    self._recovery_cleanup_tasks.pop(context.execution_id, None)
            if session.planner_rejection_limit_exhausted:
                # This is an executor-owned stop after a terminal budget
                # decision. The durable recovery above owns the outcome; do
                # not propagate cancellation into the graph driver draining
                # this completed execution.
                return
            raise
        except SubmissionRejectedError as exc:
            diagnostic = exc.acknowledgement.failure_diagnostic
            if managed:
                rejected_error = exc
                rejection_category = exc.acknowledgement.rejection_category
                recovery_reason = (
                    "submission_repair_exhausted"
                    if diagnostic is not None and diagnostic.category == "budget_exhaustion"
                    else "validation_environment_blocked"
                    if rejection_category == "validation_environment_blocked"
                    else "candidate_check_failed"
                    if rejection_category == "candidate_check_failed"
                    else "submission_format_rejected"
                )

                async def recover_rejected_submission() -> None:
                    await self._record_managed_runner_error_with_retry(context, rejected_error)
                    if recovery_reason in {
                        "candidate_check_failed",
                        "validation_environment_blocked",
                    }:
                        if await self._checkpoint_builder(
                            context,
                            "local_repair"
                            if recovery_reason == "candidate_check_failed"
                            else "validation_blocked",
                            str(rejected_error),
                        ):
                            return
                    await self._completion.request_runner_recovery(
                        context,
                        recovery_reason,
                        error_detail=str(rejected_error),
                        retry_after_recovery=False,
                        worktree_lock_held=True,
                    )

                await self._join_recovery_cleanup(
                    context.execution_id, cancellation, recover_rejected_submission()
                )
            else:
                await self._invalid_execution_contract(context, str(exc), cancellation=cancellation)
        except SubmissionRepairExhaustedError as exc:
            if managed:
                exhausted_error = exc

                async def recover_exhausted_submission() -> None:
                    await self._record_managed_runner_error_with_retry(context, exhausted_error)
                    await self._completion.request_runner_recovery(
                        context,
                        "submission_repair_exhausted",
                        error_detail=str(exhausted_error),
                        worktree_lock_held=True,
                    )

                await self._join_recovery_cleanup(
                    context.execution_id, cancellation, recover_exhausted_submission()
                )
            else:
                await self._invalid_execution_contract(context, str(exc), cancellation=cancellation)
        except InvalidExecutionContractError as exc:
            # Contract defects can surface during preflight or runner return;
            # preserve their typed outcome while settling a managed attempt.
            await self._invalid_execution_contract(context, str(exc), cancellation=cancellation)
        except Exception as exc:
            if managed:
                if session.planner_rejection_limit_exhausted:
                    await self._join_recovery_cleanup(
                        context.execution_id,
                        cancellation,
                        self._completion.request_runner_recovery(
                            context,
                            "invalid_planner_proposal",
                            error_detail="proposal_rejection_limit_exhausted",
                            retry_after_recovery=False,
                            worktree_lock_held=True,
                        ),
                    )
                    return
                # Record the runner exception before recovery mutates the
                # graph attempt.  Recovery events intentionally describe the
                # cleanup protocol, not the original transport failure; this
                # standard AgentErrorEvent is the API/journal-visible forensic
                # record and retains Codex's already-sanitized diagnostic.
                runner_error = exc

                async def recover_runner_error() -> None:
                    await self._record_managed_runner_error_with_retry(context, runner_error)
                    logger.info("managed graph runner failed before finalization: %s", runner_error)
                    await self._completion.request_runner_recovery(
                        context,
                        "runner_died"
                        if session.file_state_rejected
                        else _recovery_reason_for_finalization_error(runner_error),
                        error_detail=str(runner_error),
                        publish_snapshot_ref=not session.file_state_rejected,
                        worktree_lock_held=True,
                    )

                await self._join_recovery_cleanup(
                    context.execution_id, cancellation, recover_runner_error()
                )
            else:
                await self._agent_died(context, str(exc))

    async def _settle_pre_agent_cancellation(
        self,
        context: GraphDispatchContext,
        cancellation: ExecutionCancellation,
        *,
        baseline_recorded: bool,
    ) -> None:
        """Keep the owner until an unstarted execution has a durable disposition."""

        async def settle() -> None:
            if baseline_recorded:
                await self._completion.request_runner_recovery(
                    context,
                    "runner_died" if cancellation.runner_loss else "cancelled",
                    error_detail="runner preparation was cancelled",
                    retry_after_recovery=cancellation.retry_after_recovery,
                    worktree_lock_held=True,
                )
                return
            retry_delay = 0.1
            while True:
                try:
                    await self._agent_died(context, "runner preparation was cancelled")
                    return
                except (ConcurrencyConflictError, OperationalError) as error:
                    cause = (
                        error.__cause__ if isinstance(error, ConcurrencyConflictError) else error
                    )
                    if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                        cause
                    ):
                        raise
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 1.0)

        await self._join_recovery_cleanup(context.execution_id, cancellation, settle())

    async def _settle_cancelled_checkout_waiter(
        self, context: GraphDispatchContext, cancellation: ExecutionCancellation
    ) -> None:
        """A replacement must not mistake its own lack of a baseline for no prior owner."""
        try:
            managed = await self._settle_cancelled_waiter_without_baseline(context)
        except WorktreeSettlementError as exc:
            # Even an unexpected no-start disposition needs an observable
            # checkout fence before its registered owner can fail.
            async with self._owned_worktree_execution(context, cancellation):
                raise exc
        if not managed:
            return
        async with self._owned_worktree_execution(context, cancellation):
            await self._settle_cancelled_managed_waiter(context, cancellation)

    async def _settle_cancelled_waiter_without_baseline(
        self, context: GraphDispatchContext
    ) -> bool:
        """Settle a genuinely unstarted lease, or report a prior managed attempt."""
        delay = 0.1
        while True:
            try:
                projection = await self._controller.read_projection(context.run_id)
                lease = leases_view(projection).get(context.lease_id)
                if lease is None or (
                    lease.node_id != context.node_id
                    or lease.execution_id != context.execution_id
                    or lease.generation != context.lease_generation
                ):
                    raise WorktreeSettlementError("cancelled waiter has no matching lease")
                if execution_attempts_view(projection).get(context.execution_id) is not None:
                    return True
                if lease.state in {"revoked", "expired", "released"}:
                    return False
                if lease.state != "active":
                    raise WorktreeSettlementError("cancelled waiter has an unsettled lease")
                intent = await agent_dispatch_outbox_item(
                    self._session_factory,
                    run_id=context.run_id,
                    node_id=context.node_id,
                    lease_id=context.lease_id,
                    execution_id=context.execution_id,
                    generation=context.lease_generation,
                )
                local_first_delivery = (
                    intent is not None
                    and intent.outbox_id == context.dispatch_outbox_id
                    and intent.event_id == context.dispatch_event_id
                    and intent.attempts == context.dispatch_delivery_attempts
                    and (
                        (
                            context.dispatch_delivery_status == "pending"
                            and intent.status == "pending"
                            and intent.attempts == 0
                        )
                        or (
                            context.dispatch_delivery_status == "dispatching"
                            and intent.status in {"dispatching", "completed"}
                            and intent.attempts == 1
                        )
                    )
                )
                if not local_first_delivery:
                    # This waiter may be a redelivery behind an older process.
                    # Its own lack of a baseline cannot prove that process gone.
                    await self._ensure_previous_writer_gone(
                        context.run_id, context.execution_id, require_durable_previous=True
                    )
                payload: dict[str, object] = {
                    "lease_id": context.lease_id,
                    "execution_id": context.execution_id,
                    "reason": "runner preparation was cancelled",
                }
                max_attempts = _runtime_death_max_attempts(context)
                if max_attempts is not None:
                    payload["max_attempts"] = max_attempts
                result = await self._handle_command_retry_stale(
                    context.run_id,
                    await self._current_position(context.run_id),
                    "agent_died",
                    payload,
                )
                readback = await self._controller.read_projection(context.run_id)
                settled = leases_view(readback).get(context.lease_id)
                if execution_attempts_view(readback).get(context.execution_id) is not None:
                    return True
                if settled is not None and settled.state in {"revoked", "expired", "released"}:
                    return False
                if any(event.event_type == "command_rejected" for event in result.events):
                    raise WorktreeSettlementError("cancelled waiter disposition was rejected")
                raise WorktreeSettlementError(
                    "cancelled waiter disposition did not settle its lease"
                )
            except StaleProjectionError:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except WorktreeSettlementError:
                raise
            except (ConcurrencyConflictError, OperationalError) as exc:
                cause = exc.__cause__ if isinstance(exc, ConcurrencyConflictError) else exc
                if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                    cause
                ):
                    raise WorktreeSettlementError(
                        "cancelled waiter disposition could not be persisted"
                    ) from exc
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except Exception as exc:
                raise WorktreeSettlementError("cancelled waiter disposition is unknown") from exc

    async def _settle_cancelled_managed_waiter(
        self, context: GraphDispatchContext, cancellation: ExecutionCancellation
    ) -> None:
        """Use durable prior ownership evidence before settling a cancelled redelivery."""
        delay = 0.1
        while True:
            try:
                projection = await self._controller.read_projection(context.run_id)
                lease = leases_view(projection).get(context.lease_id)
                attempt = execution_attempts_view(projection).get(context.execution_id)
                if (
                    lease is None
                    or lease.node_id != context.node_id
                    or lease.execution_id != context.execution_id
                    or lease.generation != context.lease_generation
                    or attempt is None
                    or attempt.lease_id != context.lease_id
                    or attempt.node_id != context.node_id
                    or attempt.lease_generation != context.lease_generation
                ):
                    raise WorktreeSettlementError(
                        "cancelled managed waiter has conflicting identity"
                    )
                if attempt.state in {"recovered", "finalized"}:
                    if lease.state == "active":
                        raise WorktreeSettlementError("settled managed waiter has an active lease")
                    return
                cancelled_owner = (
                    lease.state == "revoked"
                    and run_state(projection) in {"cancelling", "cancelled"}
                    and node_states_view(projection).get(context.node_id) == "cancelled"
                )
                if lease.state != "active" and not cancelled_owner:
                    raise WorktreeSettlementError("unsettled managed waiter has no active lease")
                try:
                    await self._ensure_previous_writer_gone(
                        context.run_id, context.execution_id, require_durable_previous=True
                    )
                except ProcessQuiescenceError as exc:
                    error_type = (
                        FinalAuditSettlementError
                        if context.node_payload.get("semantic_stage") == "final_audit"
                        else WorktreeSettlementError
                    )
                    raise error_type(
                        "cancelled managed waiter could not establish quiescence"
                    ) from exc
                if attempt.state != "recovery_requested":
                    await self._completion.request_runner_recovery(
                        context,
                        "runner_died" if cancellation.runner_loss else "cancelled",
                        error_detail="runner preparation was cancelled before checkout ownership",
                        retry_after_recovery=cancellation.retry_after_recovery,
                        worktree_lock_held=True,
                    )
                    readback = await self._controller.read_projection(context.run_id)
                    accepted = execution_attempts_view(readback).get(context.execution_id)
                    if accepted is None or accepted.state not in {
                        "recovery_requested",
                        "recovered",
                        "finalized",
                    }:
                        raise WorktreeSettlementError("cancelled managed recovery was not accepted")
                # The enclosing checkout owner completes any requested recovery
                # and verifies its lease before releasing the lock.
                return
            except StaleProjectionError:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except WorktreeSettlementError:
                raise
            except (ConcurrencyConflictError, OperationalError) as exc:
                cause = exc.__cause__ if isinstance(exc, ConcurrencyConflictError) else exc
                if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                    cause
                ):
                    raise WorktreeSettlementError(
                        "cancelled managed recovery could not persist"
                    ) from exc
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except Exception as exc:
                raise WorktreeSettlementError(
                    "cancelled managed recovery could not settle"
                ) from exc

    async def _join_recovery_cleanup(
        self,
        execution_id: str,
        cancellation: ExecutionCancellation | None,
        cleanup: Coroutine[Any, Any, None],
        *,
        propagate_cancellation: bool = True,
    ) -> None:
        """Keep the exact execution owner until delegated recovery has joined."""
        cleanup_task = asyncio.create_task(cleanup)
        self._recovery_cleanup_tasks[execution_id] = cleanup_task
        if cancellation is not None:
            cancellation.recovery_cleanup_task = cleanup_task
        interrupted = False
        try:
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    interrupted = True
            cleanup_task.result()
        finally:
            if cancellation is not None:
                cancellation.recovery_cleanup_task = None
            self._recovery_cleanup_tasks.pop(execution_id, None)
        if interrupted and propagate_cancellation:
            raise asyncio.CancelledError

    async def _record_managed_runner_error_with_retry(
        self, context: GraphDispatchContext, exc: Exception
    ) -> None:
        """Retain failure evidence while the SQLite writer is temporarily busy."""
        retry_delay = 0.1
        while True:
            try:
                await self._record_managed_runner_error(context, exc)
                return
            except (ConcurrencyConflictError, OperationalError) as write_error:
                cause = (
                    write_error.__cause__
                    if isinstance(write_error, ConcurrencyConflictError)
                    else write_error
                )
                if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                    cause
                ):
                    raise
                logger.warning(
                    "SQLite contention delayed the failure diagnostic for execution %s; "
                    "retaining worktree owner",
                    context.execution_id,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 1.0)

    async def _record_managed_runner_error(
        self,
        context: GraphDispatchContext,
        exc: Exception,
    ) -> None:
        """Persist the original managed-runner failure before recovery starts."""
        from orchestrator.db import commit_with_event_outbox, create_wired_event_store_v2
        from orchestrator.workflow import AgentErrorEvent

        task_id = context.node_payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            task_id = context.node_id
        attempt_value = context.node_payload.get("attempt_number")
        attempt_num = attempt_value if isinstance(attempt_value, int) else 1
        event = AgentErrorEvent(
            run_id=context.run_id,
            task_id=task_id,
            attempt_num=attempt_num,
            error_type=type(exc).__name__,
            error_message=str(exc),
            node_id=context.node_id,
            execution_id=context.execution_id,
            failure_diagnostic=classify_failure(
                exc,
                protected_evidence_refs=(
                    (getattr(exc, "durable_audit_reference"),)
                    if isinstance(getattr(exc, "durable_audit_reference", None), str)
                    else ()
                ),
            ),
        )
        async with self._session_factory() as session:
            store = create_wired_event_store_v2(session)
            await store.append(event)
            await commit_with_event_outbox(session)

    async def _run_check(
        self, context: GraphDispatchContext, *, ownership: CheckWorkspaceOwnership | None = None
    ) -> None:
        try:
            await self._acknowledge_start(context)
            data_command = context.node_role == "data_command"
            if data_command or context.node_payload.get("semantic_stage") == "final_acceptance":
                # The outbox context can wait behind a checkout owner. Resolve
                # lease and evidence from the accepted head after that wait,
                # before any process can start against the snapshot.
                async with self._session_factory() as session:
                    projection, events, position = await GraphEventStore(
                        session
                    ).load_projection_with_tail(context.run_id)
                context = replace(
                    context,
                    graph_projection=projection,
                    graph_events=list(events),
                    graph_position=position,
                    node_payload=_node_payload(events, context.node_id, projection=projection),
                )
            async with self._artifact_store.publication():
                if data_command:
                    record = await self._run_data_command(context, ownership)
                else:
                    record = await _execute_check_command(
                        context,
                        self._artifact_store,
                        worktree_boundary=self._run_worktree_boundary,
                        process_group_signaler=self._check_process_group_signaler,
                        ownership=ownership,
                    )
                await self._submit_check_result(context, record)
        except WorktreeSettlementError:
            raise
        except CheckCommandBindingError as exc:
            await self._invalid_execution_contract(context, str(exc))
        except Exception as exc:
            await self._agent_died(context, str(exc))

    async def _run_data_command(
        self, context: GraphDispatchContext, ownership: CheckWorkspaceOwnership | None
    ) -> dict[str, Any]:
        lease = leases_view(context.graph_projection).get(context.lease_id)
        if (
            lease is None
            or lease.state != "active"
            or lease.node_id != context.node_id
            or lease.execution_id != context.execution_id
            or lease.generation != context.lease_generation
            or lease.base_snapshot_id != context.base_snapshot_id
        ):
            raise DataCommandError("data command requires an exact active lease")
        inputs = program_inputs(context.graph_projection, context.node_id)
        operation = context.node_payload["program_operation"]
        if operation.get("binding") != context.node_payload.get("command_binding"):
            raise DataCommandError("data command does not match its frozen binding")
        async with self._session_factory() as session:
            baseline = await data_command_baseline(session, context.run_id, context.worktree_path)
        observation, receipt = await execute_program_command(
            candidate=integration_candidate(context.graph_projection, context.node_id)
            if operation.get("accepted_candidate")
            else None,
            baseline=baseline,
            operation=operation,
            inputs=inputs,
            execution_id=context.execution_id,
            snapshot_id=context.base_snapshot_id,
            store=self._artifact_store,
            worktree_boundary=self._run_worktree_boundary,
            process_group_signaler=self._check_process_group_signaler,
            ownership=ownership,
        )
        (record,) = _semantic_output_records_from_submit_args(
            context, {"outputs": {"semantic_artifact": observation}}
        )
        cast(dict[str, Any], record["value"])["provenance"] = receipt.model_dump(mode="json")
        return record

    async def _run_final_gate(self, context: GraphDispatchContext) -> None:
        try:
            await self._acknowledge_start(context)
            observed_position = await self._current_position(context.run_id)
            await self._handle_command_retry_stale(
                context.run_id,
                observed_position,
                "evaluate_final_gate",
                {
                    "node_id": context.node_id,
                    "lease_id": context.lease_id,
                    "lease_generation": context.lease_generation,
                },
            )
        except Exception as exc:
            await self._agent_died(context, str(exc))

    async def _handle_agent_result(
        self,
        context: GraphDispatchContext,
        session: _AgentExecutionSession,
        result: ExecutionResult,
        *,
        started: float,
        managed: bool,
        reliable_plan_planner: bool,
        decision_v1_submission_execution: bool,
        cancellation: ExecutionCancellation | None,
        usage_recorded: bool = False,
    ) -> None:
        """Apply return/recovery policy after the runner task has returned."""
        if not usage_recorded:
            await self._record_agent_result_usage(context, result, started=started)
        if not managed:
            if not session.submitted_callback:
                await self._agent_died(context, "agent exited without submit")
            return
        if session.planner_rejection_limit_exhausted:
            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                self._completion.request_runner_recovery(
                    context,
                    "invalid_planner_proposal",
                    error_detail="proposal_rejection_limit_exhausted",
                    retry_after_recovery=False,
                    worktree_lock_held=True,
                ),
                propagate_cancellation=False,
            )
            return
        if not session.submitted_callback and session.latest_submission_rejection is not None:
            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                self._recover_after_submission_rejection(
                    context,
                    session,
                    decision_v1_submission_execution=decision_v1_submission_execution,
                    runner_returned_cleanly=result.success,
                ),
                propagate_cancellation=False,
            )
            return
        if not result.success:
            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                self._recover_after_unsuccessful_return(
                    context, session, reliable_plan_planner, result.error
                ),
                propagate_cancellation=False,
            )
            return
        if not session.submitted_callback:

            async def settle_missing_submit() -> None:
                if not await self._checkpoint_builder(
                    context, "clean_exit", _builder_return_report(result)
                ):
                    await self._recover_after_missing_submit(
                        context, session, reliable_plan_planner
                    )

            await self._join_recovery_cleanup(
                context.execution_id,
                cancellation,
                settle_missing_submit(),
                propagate_cancellation=False,
            )
            return
        await self._witness_and_finalize_agent_result(context, session, result, managed=managed)

    async def _checkpoint_builder(
        self,
        context: GraphDispatchContext,
        reason: BuilderCheckpointReason,
        report: str,
        *,
        worktree_lock_held: bool = True,
    ) -> bool:
        if task_unit_worker_candidate_view(context.graph_projection, context.node_id) is None:
            return False
        try:
            await self._completion.checkpoint_task_builder(
                context, reason, report, worktree_lock_held=worktree_lock_held
            )
        except (
            ValueError,
            CompromisedFileStateError,
            CacheScanBudgetExceededError,
            SnapshotPathLimitError,
        ) as exc:
            logger.warning("Builder checkpoint failed for %s: %s", context.execution_id, exc)
            return False
        return True

    async def _recover_after_submission_rejection(
        self,
        context: GraphDispatchContext,
        session: _AgentExecutionSession,
        *,
        decision_v1_submission_execution: bool,
        runner_returned_cleanly: bool,
    ) -> None:
        rejection_reason: Literal[
            "validation_environment_blocked",
            "candidate_check_failed",
            "submission_format_rejected",
            "submission_repair_exhausted",
        ] = next(
            category
            for category in (
                "validation_environment_blocked",
                "candidate_check_failed",
                "submission_format_rejected",
            )
            if category in session.submission_rejection_categories
        )
        if session.decision_answer_budget_exhausted:
            rejection_reason = "submission_repair_exhausted"
        acknowledgement = session.latest_submission_rejection
        if acknowledgement is None:
            raise ValueError("submission rejection state lost its acknowledgement")
        diagnostic = (
            acknowledgement.rejection_evidence.final_diagnostic
            if acknowledgement.rejection_evidence is not None
            else acknowledgement.message
        )
        if runner_returned_cleanly and rejection_reason in {
            "candidate_check_failed",
            "validation_environment_blocked",
        }:
            if await self._checkpoint_builder(
                context,
                "local_repair"
                if rejection_reason == "candidate_check_failed"
                else "validation_blocked",
                diagnostic,
            ):
                return
        await self._completion.request_runner_recovery(
            context,
            rejection_reason,
            error_detail=diagnostic,
            first_error_detail=(
                f"{session.first_submission_rejection_category}: "
                f"{session.first_submission_rejection_detail}"
                if session.first_submission_rejection_category is not None
                and session.first_submission_rejection_detail is not None
                else None
            ),
            retry_after_recovery=(
                not session.decision_answer_budget_exhausted
                and not decision_v1_submission_execution
            ),
            worktree_lock_held=True,
        )

    async def _recover_after_unsuccessful_return(
        self,
        context: GraphDispatchContext,
        session: _AgentExecutionSession,
        reliable_plan_planner: bool,
        error: str | None,
    ) -> None:
        invalid_proposal = (
            reliable_plan_planner
            and session.graph_patch_submitted
            and not session.graph_patch_accepted
        )
        await self._completion.request_runner_recovery(
            context,
            "invalid_planner_proposal" if invalid_proposal else "runner_died",
            error_detail=(
                "invalid_planner_proposal"
                if invalid_proposal
                else error or "runner returned an unsuccessful result"
            ),
            retry_after_recovery=invalid_proposal,
            worktree_lock_held=True,
        )

    async def _recover_after_missing_submit(
        self,
        context: GraphDispatchContext,
        session: _AgentExecutionSession,
        reliable_plan_planner: bool,
    ) -> None:
        invalid_proposal = (
            reliable_plan_planner
            and session.graph_patch_submitted
            and not session.graph_patch_accepted
        )
        await self._completion.request_runner_recovery(
            context,
            "invalid_planner_proposal" if invalid_proposal else "runner_died",
            error_detail=(
                "invalid_planner_proposal"
                if invalid_proposal
                else "agent exited without a successful submit"
            ),
            retry_after_recovery=invalid_proposal,
            worktree_lock_held=True,
        )

    async def _witness_and_finalize_agent_result(
        self,
        context: GraphDispatchContext,
        session: _AgentExecutionSession,
        result: ExecutionResult,
        *,
        managed: bool,
    ) -> None:
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        legacy_terminal = applicability is not None and is_decision_family_name(
            applicability.family
        )
        expected_terminal = (
            session.submitted_callback
            if managed
            else legacy_terminal
            or (
                session.submitted_callback and is_advisory_submission(_submission_contract(context))
            )
        )
        close_request_id: str | None = None
        if expected_terminal and managed:
            attempt = execution_attempts_view(
                await self._controller.read_projection(context.run_id)
            ).get(context.execution_id)
            if attempt is not None and attempt.state == "submission_staged":
                close_request_id = attempt.close_request_id
        if expected_terminal and result.completion_cause != "terminal_answer_completed":
            await self._recover_unclosed_runner(
                context, "staged runner returned without trusted terminal closure"
            )
            return
        if (
            expected_terminal
            and managed
            and not _runner_close_observation_matches(
                context.execution_id, close_request_id, session.close_delivery, result
            )
        ):
            await self._recover_unclosed_runner(
                context, "runner returned without observing its durable close obligation"
            )
            return
        witnessed = await self._completion.witness_runner_completion(
            context,
            runner_return_kind=(
                "terminal_answer_completed" if expected_terminal else "successful_return"
            ),
            close_request_id=close_request_id if expected_terminal and managed else None,
            worktree_lock_held=True,
        )
        if not witnessed:
            return
        await self._crash_barrier.wait_if_armed(
            run_id=context.run_id,
            execution_id=context.execution_id,
            point="after_witness_pre_finalization",
            observation=_crash_barrier_observation(
                context,
                point="after_witness_pre_finalization",
                attempt_state="completion_witnessed",
            ),
        )
        await self._completion.finalize_runner_execution(context, worktree_lock_held=True)
        await self._crash_barrier.wait_if_armed(
            run_id=context.run_id,
            execution_id=context.execution_id,
            point="after_commit_pre_ack",
            observation=_crash_barrier_observation(
                context, point="after_commit_pre_ack", attempt_state="finalized"
            ),
        )

    async def _recover_unclosed_runner(self, context: GraphDispatchContext, detail: str) -> None:
        await self._completion.request_runner_recovery(
            context,
            "runner_died",
            error_detail=detail,
            worktree_lock_held=True,
        )

    async def _run_join(self, context: GraphDispatchContext) -> None:
        try:
            await self._acknowledge_start(context)
            observed_position = await self._current_position(context.run_id)
            await self._handle_command_retry_stale(
                context.run_id,
                observed_position,
                "evaluate_join",
                {
                    "node_id": context.node_id,
                    "lease_id": context.lease_id,
                    "lease_generation": context.lease_generation,
                },
            )
        except Exception as exc:
            await self._agent_died(context, str(exc))

    async def _build_dispatch_context(self, item: OutboxItem) -> GraphDispatchContext:
        return await assemble_graph_dispatch_context(
            self._session_factory,
            item,
            worktree_path=self._worktree_path,
        )

    async def _request_graph_clarification(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        question: str,
    ) -> str:
        """Durably park a graph execution on one idempotent free-text question."""
        task_id = context.node_payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("request_clarification requires the asking node's task_id")
        question_id = (
            "graph-question-"
            + hashlib.sha256(f"{context.execution_id}\x00{question}".encode("utf-8")).hexdigest()[
                :24
            ]
        )
        request_id = f"graph-request-{question_id.removeprefix('graph-question-')}"

        async def persist_clarification(session: AsyncSession) -> Any:
            queue = SignalQueue(EventSignalTransport(SqliteEventStore(session)))
            return await request_graph_clarification(
                session,
                queue,
                run_id=context.run_id,
                node_id=context.node_id,
                task_id=task_id,
                step_id=(
                    str(context.node_payload["step_id"])
                    if isinstance(context.node_payload.get("step_id"), str)
                    else None
                ),
                execution_id=context.execution_id,
                attempt_num=node_attempts_view(context.graph_projection).get(context.node_id, 1),
                request_id=request_id,
                questions=[
                    ClarificationQuestion(
                        id=question_id,
                        question=question,
                        question_type="free_text",
                        placeholder="Enter your answer",
                    )
                ],
                requested_at=self._utcnow(),
            )

        pending = await self._controller.run_agent_mutation_with_admission(
            run_id=context.run_id,
            execution_id=context.execution_id,
            node_id=context.node_id,
            lease_id=context.lease_id,
            lease_generation=context.lease_generation,
            operation="clarification",
            mutation=persist_clarification,
        )
        close_phase = getattr(runner, "request_terminal_answer_completion", None)
        if callable(close_phase):
            close_result = close_phase()
            if not inspect.isawaitable(close_result):
                raise ValueError("runner clarification-stop hook is not awaitable")
            await cast(Awaitable[object], close_result)
        return json.dumps(
            {
                "status": "awaiting_user_input",
                "request_id": pending.id,
                "task_id": task_id,
            },
            sort_keys=True,
        )

    async def _require_execution_admission(
        self,
        context: GraphDispatchContext,
        operation: Literal["graph_patch", "grade", "clarification"],
    ) -> None:
        """Check current graph authority before a runner callback changes state."""
        await self._require_execution_budget(context)
        projection = await self._controller.read_projection(context.run_id)
        admission = execution_admission(
            projection,
            actor=Actor(kind=ActorKind.AGENT, node_id=context.node_id),
            operation=operation,
            execution_id=context.execution_id,
            node_id=context.node_id,
            lease_id=context.lease_id,
            lease_generation=context.lease_generation,
            now=self._utcnow(),
        )
        if admission.outcome == "rejected":
            raise ValueError(admission.reason or f"execution does not permit {operation}")

    async def _require_execution_budget(
        self,
        context: GraphDispatchContext,
        *,
        starting: bool = False,
        submission: dict[str, Any] | SubmissionInvocation | None = None,
    ) -> None:
        if self._managed_execution_override is False:
            # Explicit direct execution has no durable run or budget owner.
            # Production retains the default managed admission boundary.
            return
        async with self._session_factory() as session:
            budget = await read_execution_budget_state(
                session,
                context.run_id,
                execution_id=context.execution_id,
                node_id=context.node_id,
                now=self._utcnow(),
            )
        if (
            budget is not None
            and budget.ordinary_start_ceiling
            and context.node_kind in {"check", "join", "final_gate"}
        ):
            starting = False
        if budget is not None and (
            reason := budget.block_reason(now=self._utcnow(), starting=starting)
        ):
            if isinstance(submission, SubmissionInvocation):
                projection = await self._controller.read_projection(context.run_id)
                attempt = execution_attempts_view(projection).get(context.execution_id)
                if attempt is not None and any(
                    rejection.delivery_id == submission_delivery_id(submission)
                    for rejection in attempt.decision_answer_rejections
                ):
                    # The submission owner validates identical content and
                    # returns its existing rejection receipt without a charge.
                    return
            raise GraphExecutionBudgetExhaustedError(reason)

    async def _execute_runner_for_agent_dispatch(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        execution_context: ExecutionContext,
        on_checklist_update: Callable[[str, ChecklistStatus, str | None], Awaitable[None]],
        on_submit: Callable[..., Awaitable[SubmissionAcknowledgement]],
        *,
        on_output: Callable[[list[str]], Awaitable[None]],
        on_grade: Callable[[str, str, str | None], Awaitable[None]] | None,
        managed: bool,
        clarification_requested: asyncio.Event,
        cancellation: ExecutionCancellation | None,
    ) -> ExecutionResult | None:
        """Run one agent while treating a persisted clarification as an owned stop."""
        try:
            if managed:
                result = await self._execute_runner_with_health(
                    context,
                    runner,
                    execution_context,
                    on_checklist_update,
                    on_submit,
                    on_output=on_output,
                    on_grade=on_grade,
                    cancellation=cancellation,
                )
                return None if clarification_requested.is_set() else result
            # Direct callers intentionally lack the durable health boundary.
            result = await runner.execute(
                execution_context,
                on_checklist_update,
                on_submit,
                on_output=on_output,
                on_grade=on_grade,
            )
            return None if clarification_requested.is_set() else result
        except asyncio.CancelledError:
            if clarification_requested.is_set():
                return None
            raise
        except Exception:
            if clarification_requested.is_set():
                return None
            raise

    async def _record_agent_result_usage(
        self,
        context: GraphDispatchContext,
        result: ExecutionResult,
        *,
        started: float,
    ) -> None:
        from orchestrator.runners import extract_metrics_and_usage

        result.metrics.duration_ms = int((self._monotonic() - started) * 1000)
        metrics, usage_by_model = extract_metrics_and_usage(result)
        if usage_by_model:
            await self._controller.record_node_usage(
                context,
                usage_by_model,
                num_actions=metrics.num_actions,
            )
        if self._on_agent_usage is None:
            return
        try:
            await self._on_agent_usage(context, result)
        except Exception:
            logger.exception("graph usage observer failed")

    def _execution_context(
        self,
        context: GraphDispatchContext,
        graph_patch_callback: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
        clarification_callback: Callable[[str], Awaitable[str]] | None = None,
        graph_mcp_url: str | None = None,
        working_dir: str | None = None,
        rendered_prompt: str | None = None,
    ) -> ExecutionContext:
        if context.prepared_execution_json is not None:
            prepared = ExecutionContext.model_validate_json(context.prepared_execution_json)
            prepared.graph_patch_callback = graph_patch_callback
            prepared.clarification_callback = (
                clarification_callback
                if context.runtime_task_id is not None
                and isinstance(context.node_payload.get("task_id"), str)
                else None
            )
            prepared.graph_mcp_url = graph_mcp_url
            prepared.working_dir = working_dir or context.worktree_path
            prepared.orchestrator_base_url = self._base_url
            if rendered_prompt is not None:
                prepared.host_validation_command = context.host_validation_command
                prepared.prompt = rendered_prompt
            return prepared
        node = context.node_payload
        submission_contract = _submission_contract(context)
        reliable_plan = is_reliable_plan_planner(
            node_kind=context.node_kind, node_payload=context.node_payload
        )
        decision_submission = is_decision_submission(submission_contract)
        available_tools = resolve_dispatch_tools(
            node_kind=context.node_kind,
            node_role=context.node_role,
            available_tools=_available_tools_for_context(context),
            reliable_plan=reliable_plan and not decision_submission,
            decision_submission=decision_submission,
        )
        if context.runtime_task_id is None or not isinstance(
            context.node_payload.get("task_id"), str
        ):
            available_tools = tuple(
                tool for tool in available_tools if tool != "request_clarification"
            )
        return ExecutionContext(
            run_id=context.run_id,
            execution_id=context.execution_id,
            task_id=(
                context.runtime_task_id
                or str(node.get("task_id") or node.get("task_region_id") or context.node_id)
            ),
            working_dir=working_dir or context.worktree_path,
            prompt=rendered_prompt
            if rendered_prompt is not None
            else _prompts.prepare_runner_prompt(context)[0],
            requirements=context.requirements,
            step_id=(cast(str, node["step_id"]) if isinstance(node.get("step_id"), str) else None),
            node_id=context.node_id,
            node_kind=context.node_kind,
            node_role=context.node_role,
            graph_patch_callback=graph_patch_callback,
            clarification_callback=(
                clarification_callback
                if context.runtime_task_id is not None
                and isinstance(context.node_payload.get("task_id"), str)
                else None
            ),
            graph_mcp_url=graph_mcp_url,
            available_tools=(
                list(available_tools)
                if context.node_kind == "verifier" or available_tools
                else None
            ),
            required_tools=(
                RELIABLE_PLAN_REQUIRED_TOOL_NAMES
                if reliable_plan and not decision_submission
                else ()
            ),
            mcp_servers=cast(Any, node.get("mcp_servers")),
            work_mode=_work_mode(node.get("work_mode")),
            repository_read_only=_read_only_repository(context),
            submission_contract=submission_contract,
            host_validation_command=context.host_validation_command,
            orchestrator_base_url=self._base_url,
        )

    async def _acknowledge_start(self, context: GraphDispatchContext) -> None:
        await self._handle_command_retry_stale(
            context.run_id,
            await self._current_position(context.run_id),
            "acknowledge_start",
            {
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "execution_id": context.execution_id,
                "prompt_summary": (
                    json.loads(context.prepared_prompt_summary_json)
                    if context.prepared_prompt_summary_json is not None
                    else _prompt_summary_for_node(context)
                ),
            },
        )

    async def _record_start_heartbeat(self, context: GraphDispatchContext) -> None:
        result = await self._handle_command_retry_stale(
            context.run_id,
            await self._current_position(context.run_id),
            "record_heartbeat",
            {
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "generation": context.lease_generation,
                "ttl_seconds": MANAGED_LEASE_TTL_SECONDS,
            },
        )
        rejection = next(
            (
                event
                for event in result.events
                if event.event_type == "command_rejected"
                and event.payload.get("command_type") == "record_heartbeat"
            ),
            None,
        )
        if rejection is not None:
            reason = rejection.payload.get("reason") or "record_heartbeat rejected"
            raise ValueError(str(reason))

    async def _execute_runner_with_health(
        self,
        context: GraphDispatchContext,
        runner: AgentRunner,
        execution_context: ExecutionContext,
        on_checklist_update: Callable[[str, ChecklistStatus, str | None], Awaitable[None]],
        on_submit: Callable[..., Awaitable[SubmissionAcknowledgement]],
        *,
        on_output: Callable[[list[str]], Awaitable[None]],
        on_grade: Callable[[str, str, str | None], Awaitable[None]] | None,
        cancellation: ExecutionCancellation | None,
    ) -> ExecutionResult:
        """Run the adapter. The runner is alive exactly while ``execute()`` runs.

        The lease is heartbeated while the call is in progress. A PID the
        adapter reports is recorded only so a restarted orchestrator can stop
        that process if it outlived the server.
        """
        async with self._session_factory() as budget_session:
            budget = await read_execution_budget_state(
                budget_session, context.run_id, now=self._utcnow()
            )
        confirm_resources = (
            budget is not None and budget.policy.max_execution_wall_seconds is not None
        )
        try:
            info = runner.info
            runner_type = info.agent_runner_type.value
            capability_mode = info.runtime_observation.mode
        except (AttributeError, TypeError, ValueError):
            runner_type = type(runner).__name__[:128]
            capability_mode = "unsupported"
        reported: RunnerProcessIdentity | None = None
        reported_processes: dict[int, RunnerProcessIdentity] = {}
        metadata_refusal: ProcessQuiescenceError | None = None

        async def on_agent_metadata(metadata: dict[str, Any]) -> None:
            nonlocal reported, metadata_refusal
            raw_pid = metadata.get("pid")
            if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
                if confirm_resources or capability_mode == "host_process":
                    metadata_refusal = ProcessQuiescenceError(
                        "runner reported invalid process metadata"
                    )
                    await self._record_runner_runtime_observation_durable(
                        context,
                        runner_type=runner_type,
                        capability_mode=capability_mode,
                        identity=None,
                        state="invalid_metadata",
                        reason=str(metadata_refusal),
                        root_error=str(metadata_refusal),
                    )
                    raise metadata_refusal
                return
            identity = await asyncio.to_thread(read_runner_process_identity, raw_pid)
            if identity is None:
                if confirm_resources or capability_mode == "host_process":
                    metadata_refusal = ProcessQuiescenceError(
                        "runner reported an uninspectable process identity"
                    )
                    await self._record_runner_runtime_observation_durable(
                        context,
                        runner_type=runner_type,
                        capability_mode=capability_mode,
                        identity=None,
                        state="invalid_metadata",
                        reason=str(metadata_refusal),
                        root_error=str(metadata_refusal),
                    )
                    raise metadata_refusal
                return
            reported = identity
            reported_processes[identity.pid] = identity
            await self._record_runner_runtime_observation_durable(
                context,
                runner_type=runner_type,
                capability_mode=capability_mode,
                identity=identity,
                state="exact_identity_available",
                reason="runner reported the process doing its work",
            )

        evidence = RunnerEvidenceRecorder(
            context, self._session_factory, self._artifact_store, self._utcnow
        )
        await evidence.packet(execution_context.prompt)
        initial_state = (
            "not_yet_reported"
            if capability_mode == "host_process"
            else "non_process_owning"
            if capability_mode == "non_process_owning"
            else "unsupported"
        )
        try:
            await self._record_runner_runtime_observation_durable(
                context,
                runner_type=runner_type,
                capability_mode=capability_mode,
                identity=None,
                state=initial_state,
                reason="runner execute call admitted in this orchestrator process",
            )
        except asyncio.CancelledError:
            # No execute task was created, even if cancellation arrived while
            # the initial admission receipt was committing.
            await self._record_runner_runtime_observation_durable(
                context,
                runner_type=runner_type,
                capability_mode=capability_mode,
                identity=None,
                state="never_started",
                reason="runner execution cancelled before its execute call started",
                root_error="runner execution cancelled before its execute call started",
            )
            raise
        kwargs: dict[str, Any] = {"on_output": on_output, "on_grade": on_grade}
        if "on_agent_metadata" in inspect.signature(runner.execute).parameters:
            kwargs["on_agent_metadata"] = on_agent_metadata
        if "execution_observer" in inspect.signature(runner.execute).parameters:
            kwargs["execution_observer"] = evidence
        runner_task = asyncio.create_task(
            runner.execute(execution_context, on_checklist_update, on_submit, **kwargs)
        )

        stop_heartbeat = asyncio.Event()

        async def heartbeat() -> None:
            # Stopped by the event, never cancelled: a cancel landing inside a
            # heartbeat write can leave SQLite's write lock held and stall the
            # next writer for the full busy timeout.
            while True:
                try:
                    await asyncio.wait_for(
                        stop_heartbeat.wait(), timeout=self._runner_health_interval
                    )
                    return
                except TimeoutError:
                    await self._record_start_heartbeat(context)

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            done, _ = await asyncio.wait(
                {runner_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat_task in done:
                heartbeat_error = heartbeat_task.exception()
                if heartbeat_error is not None:
                    raise heartbeat_error
            result = await runner_task
            if cancellation is not None:
                cancellation.runner_returned_success = result.success
            return result
        finally:
            stop_heartbeat.set()
            if not runner_task.done():
                if cancellation is not None and cancellation.runner_cancel_task is None:
                    cancellation.runner_cancel_task = asyncio.ensure_future(runner.cancel())
                runner_task.cancel()
            waiters: list[asyncio.Future[Any]] = [runner_task, heartbeat_task]
            if cancellation is not None and cancellation.runner_cancel_task is not None:
                waiters.append(cancellation.runner_cancel_task)
            resource_stops: list[asyncio.Task[None]] = []
            if confirm_resources:
                # A blocked transport cancellation cannot keep a known owned
                # process running past the deadline. Stop it concurrently;
                # ownership still joins both operations and all telemetry.
                resource_stops = [
                    asyncio.create_task(stop_reported_runner_process(identity))
                    for identity in reported_processes.values()
                ]
                waiters.extend(resource_stops)
            await join_tasks_through_cancellation(waiters)
            if cancellation is not None and cancellation.runner_cancel_task is not None:
                cancel_task = cancellation.runner_cancel_task
                if cancel_task.cancelled() or cancel_task.exception() is not None:
                    raise ProcessQuiescenceError("runner cancellation did not confirm quiescence")
            if confirm_resources:
                for resource_stop in resource_stops:
                    resource_stop.result()
                if metadata_refusal is not None:
                    raise metadata_refusal
                if cancellation is not None:
                    from orchestrator.workflow import (
                        GraphRunnerResourceSettlement,
                        GraphRunnerSettledProcess,
                    )

                    if reported_processes:
                        cancellation.resource_settlement = GraphRunnerResourceSettlement(
                            mode="reported_roots",
                            reported_roots=tuple(
                                GraphRunnerSettledProcess(
                                    pid=identity.pid,
                                    process_create_time=identity.create_time,
                                    command_sha256=identity.command_sha256,
                                )
                                for identity in reported_processes.values()
                            ),
                        )
                    elif runner.info.runtime_observation.mode == "non_process_owning":
                        cancellation.resource_settlement = GraphRunnerResourceSettlement(
                            mode="non_process_owning",
                            non_process_owning_reason=runner.info.runtime_observation.reason,
                        )
                    else:
                        raise ProcessQuiescenceError(
                            "bounded runner has no supported resource ownership evidence"
                        )
            final_state = (
                "exited"
                if reported is not None
                else "non_process_exited"
                if capability_mode == "non_process_owning"
                else "unreported"
                if capability_mode == "host_process"
                else "unsupported"
            )
            await self._note_runner_runtime(
                context,
                runner_type=runner_type,
                capability_mode=capability_mode,
                identity=reported,
                state=final_state,
                reason="runner execute call returned and owned resources were joined",
                root_error=(
                    "host-process runner returned without reporting its process identity"
                    if final_state == "unreported"
                    else None
                ),
            )

    async def _record_runner_runtime_observation_durable(
        self, context: GraphDispatchContext, **kwargs: Any
    ) -> None:
        """Persist process admission without abandoning a retry on cancellation."""

        async def persist() -> None:
            retry_delay = 0.1
            while True:
                try:
                    await self._record_runner_runtime_observation(context, **kwargs)
                    return
                except (ConcurrencyConflictError, OperationalError) as error:
                    cause = (
                        error.__cause__ if isinstance(error, ConcurrencyConflictError) else error
                    )
                    if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                        cause
                    ):
                        raise
                    logger.warning(
                        "SQLite contention delayed runner process identity for execution %s; "
                        "retaining its owner",
                        context.execution_id,
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 1.0)

        task = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise

    async def _note_runner_runtime(self, context: GraphDispatchContext, **kwargs: Any) -> None:
        """Record an advisory runtime observation without failing the runner.

        These observations only tell a restarted server which process to stop,
        so a transient write failure is logged instead of aborting the work.
        """
        try:
            await self._record_runner_runtime_observation(context, **kwargs)
        except Exception:
            logger.warning(
                "could not record runner runtime observation for execution %s",
                context.execution_id,
                exc_info=True,
            )

    async def _latest_close_delivery(
        self,
        session: AsyncSession,
        run_id: str,
        close_request_id: str,
    ) -> Any | None:
        from orchestrator.workflow import GraphRunnerCloseDeliveryObserved

        row = (
            await session.scalars(
                select(EventV2Model)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_runner_close_delivery_observed",
                    func.json_extract(EventV2Model.payload, "$.close_request_id")
                    == close_request_id,
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        ).first()
        return (
            GraphRunnerCloseDeliveryObserved.model_validate(json.loads(row.payload))
            if row is not None
            else None
        )

    async def _record_close_delivery(
        self,
        context: GraphDispatchContext,
        close_request_id: str,
        state: str,
        *,
        transport_session_id: str | None = None,
        reason: str | None = None,
    ) -> RunnerExecutionCloseDelivery | None:
        """Commit an exact delivery boundary before sending an unrepeatable stop."""
        from orchestrator.db import commit_with_event_outbox, create_wired_event_store_v2
        from orchestrator.workflow import GraphRunnerCloseDeliveryObserved

        async with self._session_factory() as session:
            await session.execute(sql_text("BEGIN IMMEDIATE"))
            previous = await self._latest_close_delivery(session, context.run_id, close_request_id)
            if state == "delivery_started" and previous is not None:
                await session.rollback()
                if previous.state in {"stop_sent", "already_completed"}:
                    if previous.transport_session_id is None:
                        raise ValueError("close delivery observation lacks transport identity")
                    return RunnerExecutionCloseDelivery(
                        execution_id=context.execution_id,
                        close_request_id=close_request_id,
                        transport_session_id=previous.transport_session_id,
                        disposition=previous.state,
                    )
                raise ValueError("runner close delivery is ambiguous; recovery is required")
            if state != "delivery_started" and (
                previous is None or previous.state != "delivery_started"
            ):
                await session.rollback()
                raise ValueError("runner close delivery has no durable start observation")
            event = GraphRunnerCloseDeliveryObserved(
                timestamp=self._utcnow(),
                run_id=context.run_id,
                execution_id=context.execution_id,
                close_request_id=close_request_id,
                state=cast(
                    Literal[
                        "delivery_started",
                        "stop_sent",
                        "already_completed",
                        "delivery_failed",
                    ],
                    state,
                ),
                transport_session_id=transport_session_id,
                reason=reason[:1_000] if reason else None,
            )
            await create_wired_event_store_v2(session).append(event)
            await commit_with_event_outbox(session)
        return None

    async def _record_runner_runtime_observation(
        self,
        context: GraphDispatchContext,
        *,
        runner_type: str,
        capability_mode: Literal["host_process", "non_process_owning", "unsupported"] | None = None,
        identity: RunnerProcessIdentity | None,
        state: Literal[
            "preparing",
            "not_yet_reported",
            "exact_identity_available",
            "invalid_metadata",
            "unreported",
            "unsupported",
            "non_process_owning",
            "non_process_exited",
            "process_tree_quiesced",
            "never_started",
            "missing",
            "exited",
        ],
        reason: str,
        root_error: str | None = None,
        resource_settlement: "GraphRunnerResourceSettlement | None" = None,
    ) -> None:
        from orchestrator.db import commit_with_event_outbox, create_wired_event_store_v2
        from orchestrator.workflow import GraphRunnerRuntimeObserved

        event = GraphRunnerRuntimeObserved(
            timestamp=self._utcnow(),
            run_id=context.run_id,
            node_id=context.node_id,
            execution_id=context.execution_id,
            lease_id=context.lease_id,
            lease_generation=context.lease_generation,
            runner_type=runner_type[:128],
            capability_mode=capability_mode,
            state=state,
            pid=identity.pid if identity is not None else None,
            process_create_time=(identity.create_time if identity is not None else None),
            command_sha256=(identity.command_sha256 if identity is not None else None),
            reason=reason[:1_000],
            root_error=root_error[:1_000] if root_error else None,
            resource_settlement=resource_settlement,
        )
        async with self._session_factory() as session:
            await create_wired_event_store_v2(session).append(event)
            await commit_with_event_outbox(session)

    async def _submit_callback(
        self,
        context: GraphDispatchContext,
        grades: list[tuple[str, str, str | None]],
        *,
        output_records: list[dict[str, object]] | None = None,
        worktree_lock_held: bool | None = None,
        quality_gate: bool = True,
    ) -> SubmissionAcknowledgement:
        """Compatibility entry point delegating to the canonical staging owner."""
        runtime = self._general_submission_runtime()
        return await GeneralSubmissionOrchestrator(runtime).submit(
            context,
            grades,
            output_records,
            worktree_lock_held=worktree_lock_held,
            quality_gate=quality_gate,
        )

    async def _read_submission_acknowledgement(
        self,
        context: GraphDispatchContext,
    ) -> SubmissionAcknowledgement | None:
        """Map canonical attempt state to the three runner-facing dispositions."""
        projection = await self._controller.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        if attempt is None or attempt.state == "baseline_captured":
            return None
        graph_position = await self._current_position(context.run_id)
        if attempt.state == "finalized" and attempt.completion_disposition == "finalized_accepted":
            return SubmissionAcknowledgement(
                disposition="finalized_accepted",
                message="submission is durably finalized and accepted",
                execution_id=context.execution_id,
                graph_position=graph_position,
            )
        if attempt.state in {"submission_staged", "completion_witnessed"}:
            return SubmissionAcknowledgement(
                disposition="durably_staged",
                message=(
                    "submission is durably staged and pending finalization; "
                    "it is not yet accepted or completed"
                ),
                execution_id=context.execution_id,
                graph_position=graph_position,
            )
        reason = attempt.recovery_reason or attempt.completion_disposition or attempt.state
        return SubmissionAcknowledgement(
            disposition="rejected",
            message=(f"submission was not accepted; durable recovery disposition: {reason}")[
                :4_096
            ],
            execution_id=context.execution_id,
            graph_position=graph_position,
        )

    async def _ensure_submission_gate_baseline(
        self,
        context: GraphDispatchContext,
        boundary: RunnerBoundaryCapture,
    ) -> SubmissionGateBaseline:
        """Capture a pre-agent baseline once and make it canonical before execution."""
        existing = await self._find_submission_gate_baseline(context)
        if existing is not None:
            if existing.base_tree_sha != boundary.snapshot.tree_sha:
                raise SubmissionQualityGateError(
                    "submission quality gate baseline does not match the durable "
                    "runner baseline tree"
                )
            return existing
        resolved_commands = await self._run_worktree_boundary(
            resolve_submission_gate_commands_at_snapshot,
            node_payload=context.node_payload,
            dynamic_feature=routine_snapshot_dynamic_feature_view(context.graph_projection),
            worktree_path=context.worktree_path,
            snapshot_commit_sha=boundary.snapshot.commit_sha,
            lock_held=True,
        )
        baseline = await capture_submission_gate_baseline(
            run_id=context.run_id,
            node_id=context.node_id,
            execution_id=context.execution_id,
            lease_id=context.lease_id,
            lease_generation=context.lease_generation,
            base_snapshot_id=context.base_snapshot_id,
            base_tree_sha=boundary.snapshot.tree_sha,
            node_payload=context.node_payload,
            dynamic_feature=routine_snapshot_dynamic_feature_view(context.graph_projection),
            worktree_path=context.worktree_path,
            snapshot_commit_sha=boundary.snapshot.commit_sha,
            resolved_commands=resolved_commands,
            ownership=self._gate_ownership(
                context,
                phase="baseline",
                base_tree_sha=boundary.snapshot.tree_sha,
                candidate_tree_sha=None,
            ),
        )
        aggregate_fingerprint = (
            hashlib.sha256(
                json.dumps(
                    sorted(baseline.failure_fingerprints),
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if baseline.failure_fingerprints
            else None
        )
        await self._persist_submission_gate_audit(
            context,
            phase="baseline",
            base_tree_sha=baseline.base_tree_sha,
            candidate_tree_sha=None,
            status=baseline.status,
            failure_fingerprint=aggregate_fingerprint,
            report=baseline.model_dump(mode="json"),
        )
        return baseline

    async def _find_submission_gate_baseline(
        self, context: GraphDispatchContext
    ) -> SubmissionGateBaseline | None:
        from orchestrator.db import GraphSubmissionGateAuditRepository

        async with self._session_factory() as session:
            audit = await GraphSubmissionGateAuditRepository(session).latest_baseline(
                context.run_id, context.execution_id
            )
        if audit is None:
            return None
        try:
            baseline = SubmissionGateBaseline.model_validate(audit.report)
        except ValidationError as exc:
            raise SubmissionQualityGateError(
                "durable submission quality gate baseline is malformed"
            ) from exc
        expected = (
            context.run_id,
            context.node_id,
            context.execution_id,
            context.lease_id,
            context.lease_generation,
            context.base_snapshot_id,
        )
        observed = (
            baseline.run_id,
            baseline.node_id,
            baseline.execution_id,
            baseline.lease_id,
            baseline.lease_generation,
            baseline.base_snapshot_id,
        )
        if observed != expected:
            raise SubmissionQualityGateError(
                "durable submission quality gate baseline authority does not match "
                "the active execution"
            )
        return baseline

    async def _load_submission_gate_baseline(
        self, context: GraphDispatchContext
    ) -> SubmissionGateBaseline:
        baseline = await self._find_submission_gate_baseline(context)
        if baseline is None:
            raise SubmissionQualityGateError(
                "submission quality gate has no durable pre-change baseline for "
                "the active execution"
            )
        return baseline

    async def _persist_submission_gate_failure(
        self,
        context: GraphDispatchContext,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> str:
        failed_result = (
            error.report if isinstance(error.report, SubmissionGateCommandResult) else None
        )
        report: dict[str, Any] = {
            "schema_version": 1,
            "message": str(error)[:4_096],
            "results": (
                [failed_result.model_dump(mode="json")] if failed_result is not None else []
            ),
        }
        return await self._persist_submission_gate_audit(
            context,
            phase="submission",
            base_tree_sha=baseline.base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
            status="failed",
            failure_fingerprint=(
                submission_gate_failure_fingerprint(failed_result)
                if failed_result is not None
                else None
            ),
            report=report,
        )

    async def _persist_submission_gate_audit(
        self,
        context: GraphDispatchContext,
        *,
        phase: str,
        base_tree_sha: str,
        candidate_tree_sha: str | None,
        status: str,
        failure_fingerprint: str | None,
        report: dict[str, Any],
    ) -> str:
        """Atomically append canonical provenance and its disposable read model."""
        from orchestrator.db import (
            GraphSubmissionGateAuditRepository,
            commit_with_event_outbox,
            create_wired_event_store_v2,
        )
        from orchestrator.workflow import GraphSubmissionGateAudited

        timestamp = self._utcnow()
        event = GraphSubmissionGateAudited(
            timestamp=timestamp,
            run_id=context.run_id,
            node_id=context.node_id,
            execution_id=context.execution_id,
            phase=phase,
            base_snapshot_id=context.base_snapshot_id,
            base_tree_sha=base_tree_sha,
            candidate_tree_sha=candidate_tree_sha,
            status=status,
            failure_fingerprint=failure_fingerprint,
            report=report,
        )
        async with self._session_factory() as session:
            (stored,) = await create_wired_event_store_v2(session).append(event)
            await GraphSubmissionGateAuditRepository(session).append(
                canonical_position=stored.position,
                run_id=event.run_id,
                node_id=event.node_id,
                execution_id=event.execution_id,
                phase=event.phase,
                base_snapshot_id=event.base_snapshot_id,
                base_tree_sha=event.base_tree_sha,
                candidate_tree_sha=event.candidate_tree_sha,
                status=event.status,
                failure_fingerprint=event.failure_fingerprint,
                report=event.report,
                created_at=event.timestamp,
            )
            await commit_with_event_outbox(session)
        return f"graph-event:{context.run_id}:{stored.position}"

    async def _record_runner_preparation_durable(
        self,
        context: GraphDispatchContext,
        baseline: RunnerBoundaryCapture,
        runner: AgentRunner,
    ) -> None:
        """Drain baseline and pre-start receipts before propagating cancellation."""

        async def persist() -> None:
            retry_delay = 0.1
            while True:
                try:
                    await self._record_runner_baseline(context, baseline)
                    break
                except (ConcurrencyConflictError, OperationalError) as error:
                    cause = (
                        error.__cause__ if isinstance(error, ConcurrencyConflictError) else error
                    )
                    if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                        cause
                    ):
                        raise
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 1.0)
            await self._record_runner_runtime_observation_durable(
                context,
                runner_type=runner.info.agent_runner_type.value,
                capability_mode=runner.info.runtime_observation.mode,
                identity=None,
                state="preparing",
                reason="runner execute call has not started",
            )

        task = asyncio.create_task(persist())
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
        task.result()
        if interrupted:
            raise asyncio.CancelledError

    async def _record_runner_baseline(
        self, context: GraphDispatchContext, baseline: RunnerBoundaryCapture
    ) -> None:
        result = await self._handle_command_retry_stale(
            context.run_id,
            await self._current_position(context.run_id),
            "record_runner_baseline",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "lease_base_snapshot_id": context.base_snapshot_id,
                "baseline_snapshot_id": baseline.snapshot.id,
                "baseline_snapshot_ref": baseline.snapshot.ref,
                "baseline_commit_sha": baseline.snapshot.commit_sha,
                "baseline_tree_sha": baseline.snapshot.tree_sha,
                "entries": baseline.entries,
                "boundary_hash": baseline.boundary_hash,
                "cache_authority_hash": context.cache_authority_hash,
                "cache_roots": baseline.cache_roots,
                "cache_status_evidence": baseline.cache_status_evidence,
            },
        )
        reason = _callback_conflict_reason(result.events)
        if reason is not None:
            raise ValueError(f"runner baseline rejected: {reason}")

    async def _dispatch_validation_environment_resolution(self, item: OutboxItem) -> None:
        """Restore the operator-selected snapshot before making the node ready."""
        payload = item.payload
        required = (
            "resolution_id",
            "node_id",
            "execution_id",
            "recovery_id",
            "snapshot_selection",
            "snapshot_id",
            "snapshot_ref",
            "commit_sha",
            "tree_sha",
        )
        if not all(isinstance(payload.get(key), str) and payload.get(key) for key in required):
            raise RecoveryRestoreError("validation environment resolution identity is malformed")
        snapshot_id = str(payload["snapshot_id"])
        snapshot_ref = str(payload["snapshot_ref"])
        commit_sha = str(payload["commit_sha"])
        tree_sha = str(payload["tree_sha"])
        await self._run_worktree_boundary(
            ensure_snapshot_ref,
            self._worktree_path,
            snapshot_id,
            expected_ref=snapshot_ref,
            expected_commit_sha=commit_sha,
            expected_tree_sha=tree_sha,
            lock_held=True,
        )
        await self._run_worktree_boundary(
            restore_baseline_worktree,
            self._worktree_path,
            snapshot_id,
            expected_tree_sha=tree_sha,
            lock_held=True,
        )
        await self._handle_command_retry_stale(
            item.run_id,
            await self._current_position(item.run_id),
            "complete_validation_environment_blockage_resolution",
            {key: payload[key] for key in required},
        )

    async def _dispatch_snapshot_publish(
        self, item: OutboxItem, *, worktree_lock_held: bool = False
    ) -> None:
        """Compatibility seam; snapshot publication lives behind the outbox owner."""
        await self._snapshot_publication.dispatch(
            item,
            worktree_lock_held=worktree_lock_held,
        )

    async def _submit_check_result(
        self,
        context: GraphDispatchContext,
        record: dict[str, Any],
    ) -> None:
        observed_position = await self._current_position(context.run_id)
        payload = {
            "output_records": [record],
        }
        result = await self._handle_command_retry_stale(
            context.run_id,
            observed_position,
            "submit_callback",
            {
                "node_id": context.node_id,
                "execution_id": context.execution_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "base_snapshot_id": context.base_snapshot_id,
                "observed_graph_position": observed_position,
                "idempotency_key": f"{context.dispatch_event_id}:{context.execution_id}:check",
                "payload_hash": _payload_hash(payload),
                "payload": payload,
            },
            command_observation=context.node_role == "data_command",
        )
        if context.node_role == "data_command":
            for event in result.events:
                if event.event_type in {"command_rejected", "callback_rejected_conflict"}:
                    raise DataCommandError(str(event.payload.get("reason")))

    async def _submit_graph_patch_callback(
        self,
        context: GraphDispatchContext,
        patch_payload: dict[str, Any],
        *,
        managed: bool = True,
    ) -> str:
        if not _can_submit_graph_patch(context):
            msg = f"node {context.node_id} is not authorized to submit graph patches"
            raise ValueError(msg)
        observed_position = await self._current_position(context.run_id)
        payload: dict[str, object] = dict(patch_payload)
        full_validation_diagnostics = _full_raw_patch_validation_diagnostics(
            patch_payload,
            context.node_id,
        )
        result = await self._handle_command_retry_stale(
            context.run_id,
            observed_position,
            "submit_patch",
            payload,
            proposed_by_node_id=context.node_id,
            actor_role=context.node_role,
            agent_context=context if managed else None,
        )
        accepted = [event for event in result.events if event.event_type == "graph_patch_accepted"]
        reconciled_patch_id = getattr(result, "reconciled_patch_id", None)
        if reconciled_patch_id is not None:
            reconciled_successors = getattr(
                result,
                "reconciled_successor_planner_node_ids",
                (),
            )
            return (
                f"graph patch {reconciled_patch_id} accepted (reconciled durable result); "
                "successor planner nodes: "
                f"{json.dumps(list(reconciled_successors), sort_keys=True)}"
            )
        if accepted:
            patch_id = accepted[0].payload.get("patch_id", payload.get("patch_id", "unknown"))
            raw_successors = accepted[0].payload.get("successor_planner_node_ids")
            successors = (
                [item for item in cast(list[object], raw_successors) if isinstance(item, str)]
                if isinstance(raw_successors, list)
                else []
            )
            return (
                f"graph patch {patch_id} accepted; "
                f"successor planner nodes: {json.dumps(successors, sort_keys=True)}"
            )

        rejection = next(
            (
                event
                for event in result.events
                if event.event_type in {"graph_patch_rejected", "command_rejected"}
            ),
            None,
        )
        if rejection is not None:
            response = render_rejected_graph_patch_response(
                result.events,
                patch_payload,
                full_validation_diagnostics,
            )
            if response is not None:
                return response

        return "graph patch command completed without accepted or rejected patch event"

    async def _decision_answer_rejection_count(self, context: GraphDispatchContext) -> int:
        projection = await self._controller.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        return len(attempt.decision_answer_rejections) if attempt is not None else 0

    async def _reliable_plan_rejection_limit_reached(self, context: GraphDispatchContext) -> bool:
        limit = _reliable_plan_rejection_limit(context)
        if limit is None:
            return False
        async with self._session_factory() as session:
            count = await GraphEventStore(session).reliable_plan_rejection_count(
                context.run_id, context.node_id
            )
        return count >= limit

    async def _agent_died(self, context: GraphDispatchContext, reason: str) -> None:
        payload: dict[str, object] = {
            "lease_id": context.lease_id,
            "execution_id": context.execution_id,
            "reason": reason or "runtime_process_died",
        }
        max_attempts = _runtime_death_max_attempts(context)
        if max_attempts is not None:
            payload["max_attempts"] = max_attempts
        await self._handle_command_retry_stale(
            context.run_id,
            await self._current_position(context.run_id),
            "agent_died",
            payload,
        )

    async def _settle_final_audit_source_failure(
        self,
        context: GraphDispatchContext,
        error: FinalAuditSnapshotDriftError | FinalAuditSnapshotUnavailableError,
    ) -> None:
        """Retain the no-start owner until its diagnostic is durable."""
        error_class = (
            "final_audit_snapshot_drift"
            if isinstance(error, FinalAuditSnapshotDriftError)
            else "final_audit_snapshot_unavailable"
        )
        retry_delay = 0.1
        while True:
            try:
                projection = await self._controller.read_projection(context.run_id)
                lease = leases_view(projection).get(context.lease_id)
                attempt = execution_attempts_view(projection).get(context.execution_id)
                if lease is None or (
                    lease.node_id != context.node_id
                    or lease.execution_id != context.execution_id
                    or lease.generation != context.lease_generation
                ):
                    raise FinalAuditSettlementError(
                        "audit source failure has no matching durable lease"
                    )
                if attempt is not None:
                    if attempt.lease_id != context.lease_id:
                        raise FinalAuditSettlementError(
                            "audit source failure has a conflicting managed attempt"
                        )
                    if attempt.state in {"finalized", "recovered"}:
                        if lease.state == "active":
                            raise FinalAuditSettlementError(
                                "settled audit attempt still has an active lease"
                            )
                        return
                    if attempt.state == "recovery_requested":
                        await self._ensure_previous_writer_gone(
                            context.run_id,
                            context.execution_id,
                            require_durable_previous=True,
                        )
                        await self._finish_owned_recovery(context, attempt.recovery_id)
                        return
                    if lease.state != "active":
                        raise FinalAuditSettlementError(
                            "unsettled audit attempt has no active lease"
                        )
                    await self._ensure_previous_writer_gone(
                        context.run_id,
                        context.execution_id,
                        require_durable_previous=True,
                    )
                    await self._record_managed_runner_error_with_retry(context, error)
                    await self._completion.request_runner_recovery(
                        context,
                        "validation_environment_blocked",
                        error_detail=f"{error_class}: {error}",
                        retry_after_recovery=False,
                        worktree_lock_held=True,
                    )
                    readback = await self._controller.read_projection(context.run_id)
                    recovered = execution_attempts_view(readback).get(context.execution_id)
                    if recovered is None or recovered.state not in {
                        "recovery_requested",
                        "recovered",
                        "finalized",
                    }:
                        raise FinalAuditSettlementError(
                            "audit managed recovery was not durably accepted"
                        )
                    if recovered.state == "recovery_requested":
                        await self._finish_owned_recovery(context, recovered.recovery_id)
                    elif (
                        settled_lease := leases_view(readback).get(context.lease_id)
                    ) is None or settled_lease.state == "active":
                        raise FinalAuditSettlementError(
                            "settled audit attempt still has an active or missing lease"
                        )
                    return
                if lease.state in {"revoked", "expired", "released"}:
                    return
                if lease.state != "active" or run_state(projection) != "active":
                    raise FinalAuditSettlementError(
                        "audit source failure has an unsettled lifecycle or lease"
                    )
                result = await self._handle_command_retry_stale(
                    context.run_id,
                    await self._current_position(context.run_id),
                    "dispatch_failed",
                    {
                        "node_id": context.node_id,
                        "lease_id": context.lease_id,
                        "execution_id": context.execution_id,
                        "lease_generation": context.lease_generation,
                        "reason": f"{error_class}: {error}",
                        "error_class": error_class,
                    },
                )
                if any(event.event_type == "command_rejected" for event in result.events):
                    readback = await self._controller.read_projection(context.run_id)
                    if leases_view(readback).get(
                        context.lease_id
                    ) != lease or context.execution_id in execution_attempts_view(readback):
                        continue
                    raise FinalAuditSettlementError(
                        "audit no-start disposition was rejected without a state change"
                    )
                readback = await self._controller.read_projection(context.run_id)
                settled = leases_view(readback).get(context.lease_id)
                if settled is None or settled.state != "revoked":
                    raise FinalAuditSettlementError(
                        "audit no-start disposition did not revoke its exact lease"
                    )
                return
            except StaleProjectionError:
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 1.0)
            except FinalAuditSettlementError:
                raise
            except (ProcessQuiescenceError, GitError) as exc:
                raise FinalAuditSettlementError(
                    "audit source failure could not establish quiescence"
                ) from exc
            except (ConcurrencyConflictError, OperationalError) as write_error:
                cause = (
                    write_error.__cause__
                    if isinstance(write_error, ConcurrencyConflictError)
                    else write_error
                )
                if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                    cause
                ):
                    raise FinalAuditSettlementError(
                        "audit source failure could not persist its disposition"
                    ) from write_error
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 1.0)
            except Exception as exc:
                # Unexpected failures are not evidence that the checkout was
                # restored; the enclosing owner must remain fenced.
                raise FinalAuditSettlementError(
                    "audit source failure could not complete managed recovery"
                ) from exc

    async def _finish_owned_pending_recovery(
        self, context: GraphDispatchContext, *, retain_unsettled: bool = False
    ) -> None:
        """Drain this owner's recovery before another granted execution enters."""
        delay = 0.1
        while True:
            try:
                projection = await self._controller.read_projection(context.run_id)
                attempt = execution_attempts_view(projection).get(context.execution_id)
                if attempt is None:
                    return
                lease = leases_view(projection).get(context.lease_id)
                if (
                    attempt.lease_id != context.lease_id
                    or attempt.node_id != context.node_id
                    or attempt.lease_generation != context.lease_generation
                    or lease is None
                    or lease.node_id != context.node_id
                    or lease.execution_id != context.execution_id
                    or lease.generation != context.lease_generation
                ):
                    raise WorktreeSettlementError("managed owner has conflicting lease identity")
                if attempt.state in {"recovered", "finalized"}:
                    if lease.state == "active":
                        raise WorktreeSettlementError("settled managed owner has an active lease")
                    return
                cancelled_owner = (
                    lease.state == "revoked"
                    and run_state(projection) in {"cancelling", "cancelled"}
                    and node_states_view(projection).get(context.node_id) == "cancelled"
                )
                if lease.state != "active" and not cancelled_owner:
                    raise WorktreeSettlementError("unsettled managed owner has no active lease")
                if attempt.state != "recovery_requested":
                    if retain_unsettled:
                        raise WorktreeSettlementError(
                            "managed owner remains unsettled after a failed execution"
                        )
                    prior_attempt = context.execution_id in execution_attempts_view(
                        context.graph_projection
                    )
                    await self._ensure_previous_writer_gone(
                        context.run_id,
                        context.execution_id,
                        require_durable_previous=prior_attempt,
                    )
                    await self._completion.request_runner_recovery(
                        context,
                        "cancelled" if cancelled_owner else "runner_died",
                        error_detail="managed execution exited before durable settlement",
                        retry_after_recovery=False,
                        worktree_lock_held=True,
                    )
                    readback = await self._controller.read_projection(context.run_id)
                    accepted = execution_attempts_view(readback).get(context.execution_id)
                    if accepted is None or accepted.state not in {
                        "recovery_requested",
                        "recovered",
                        "finalized",
                    }:
                        raise WorktreeSettlementError("managed owner recovery was not accepted")
                    continue
                await self._finish_owned_recovery(context, attempt.recovery_id)
                return
            except StaleProjectionError:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except WorktreeSettlementError:
                raise
            except (ConcurrencyConflictError, OperationalError) as exc:
                cause = exc.__cause__ if isinstance(exc, ConcurrencyConflictError) else exc
                if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                    cause
                ):
                    raise WorktreeSettlementError(
                        "pending recovery could not be persisted"
                    ) from exc
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
            except Exception as exc:
                raise WorktreeSettlementError(
                    "pending recovery could not settle the checkout"
                ) from exc

    async def _finish_owned_recovery(
        self, context: GraphDispatchContext, recovery_id: str | None
    ) -> None:
        """Complete the durable effect before handing the checkout to queued work."""
        if recovery_id is None:
            raise WorktreeSettlementError("runner recovery has no durable identity")
        item = await runner_recovery_outbox_item(
            self._session_factory,
            run_id=context.run_id,
            execution_id=context.execution_id,
            recovery_id=recovery_id,
        )
        if item is None or item.status not in {"pending", "dispatching"}:
            raise WorktreeSettlementError("runner recovery has no deliverable durable intent")
        # The recovery effect is idempotent. Its original outbox row remains
        # untouched and can later be acknowledged by normal dispatch. The
        # shared checkout lock prevents that delivery from running alongside
        # this direct execution.
        await self._dispatch_runner_recovery(item, worktree_lock_held=True)
        projection = await self._controller.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        lease = leases_view(projection).get(context.lease_id)
        if (
            attempt is None
            or attempt.recovery_id != recovery_id
            or attempt.state not in {"recovered", "finalized"}
            or lease is None
            or lease.node_id != context.node_id
            or lease.execution_id != context.execution_id
            or lease.generation != context.lease_generation
            or lease.state == "active"
        ):
            raise WorktreeSettlementError("runner recovery did not settle its exact lease")

    async def _dispatch_failed(
        self,
        run_id: str,
        *,
        node_id: str,
        lease_id: str,
        execution_id: str,
        lease_generation: int,
        reason: str,
        error_class: Literal[
            "agent_binding_missing",
            "invalid_execution_contract",
            "final_audit_snapshot_drift",
            "final_audit_snapshot_unavailable",
        ],
    ) -> None:
        if not await self._agent_dispatch_is_allowed(run_id):
            return
        projection = await self._controller.read_projection(run_id)
        lease = leases_view(projection).get(lease_id)
        if lease is None or lease.state != "active":
            return
        await self._handle_command_retry_stale(
            run_id,
            await self._current_position(run_id),
            "dispatch_failed",
            {
                "node_id": node_id,
                "lease_id": lease_id,
                "execution_id": execution_id,
                "lease_generation": lease_generation,
                "reason": reason,
                "error_class": error_class,
            },
        )

    async def _invalid_execution_contract(
        self,
        context: GraphDispatchContext,
        reason: str,
        *,
        cancellation: ExecutionCancellation | None = None,
    ) -> None:
        """Conclude deterministic node-contract defects without retry recovery."""

        async def settle_contract_failure() -> None:
            projection = await self._controller.read_projection(context.run_id)
            attempt = execution_attempts_view(projection).get(context.execution_id)
            if attempt is not None:
                if attempt.state in {"recovered", "finalized", "recovery_requested"}:
                    return
                await self._record_managed_runner_error_with_retry(
                    context, InvalidExecutionContractError(reason)
                )
                await self._completion.request_runner_recovery(
                    context,
                    "invalid_planner_proposal",
                    error_detail=reason,
                    retry_after_recovery=False,
                    worktree_lock_held=True,
                )
                return
            await self._handle_command_retry_stale(
                context.run_id,
                await self._current_position(context.run_id),
                "agent_died",
                {
                    "lease_id": context.lease_id,
                    "execution_id": context.execution_id,
                    "reason": reason,
                    "failure_class": "invalid_plan_failure",
                    "error_class": "invalid_execution_contract",
                },
            )

        if cancellation is not None:
            await self._join_recovery_cleanup(
                context.execution_id, cancellation, settle_contract_failure()
            )
        else:
            await settle_contract_failure()

    async def _handle_command_retry_stale(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object],
        *,
        proposed_by_node_id: str | None = None,
        actor_role: str | None = None,
        agent_context: GraphDispatchContext | None = None,
        preserve_observed_graph_position: bool = False,
        command_observation: bool = False,
    ) -> GraphCommandResult:
        """Issue a graph command, retrying stale-projection races and transient DB locks.

        Two independent, retriable failure modes can surface from
        ``GraphController.handle_command``: a losing optimistic-concurrency
        race (``StaleProjectionError``, re-read position and resend), and a
        transient SQLite write-lock contention error (``OperationalError``
        with "database is locked"/"database is busy", back off briefly and
        resend the same payload — mirrors ``OutboxDispatcher._retry_locked``).
        Both share this method's retry budget.
        """
        current_position = expected_position
        retry_payload = dict(payload)
        delay_seconds = 0.1
        for attempt in range(MAX_STALE_COMMAND_RETRIES + 1):
            try:
                command_context = (
                    PatchCommandContext(
                        run_id=run_id,
                        current_graph_position=current_position,
                        proposed_by_node_id=proposed_by_node_id,
                        actor_role=actor_role,
                        execution_id=(agent_context.execution_id if agent_context else None),
                        lease_id=(agent_context.lease_id if agent_context else None),
                        lease_generation=(
                            agent_context.lease_generation if agent_context else None
                        ),
                    )
                    if proposed_by_node_id is not None and actor_role is not None
                    else GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=current_position,
                    )
                )
                if command_observation or command_type in {
                    "record_runner_baseline",
                    "stage_runner_submission",
                    "witness_runner_completion",
                    "checkpoint_task_builder",
                    "finalize_runner_execution",
                    "request_runner_recovery",
                }:
                    return await self._controller.handle_runtime_boundary_command(
                        run_id,
                        current_position,
                        command_type,
                        retry_payload,
                        self._runtime_boundary_capability,
                        context=command_context,
                    )
                return await self._controller.handle_command(
                    run_id, current_position, command_type, retry_payload, context=command_context
                )
            except OperationalError as exc:
                if (
                    graph_write_retry_disposition(
                        exc,
                        retries_used=attempt,
                        retry_limit=MAX_STALE_COMMAND_RETRIES,
                    )
                    is GraphWriteRetryDisposition.PROPAGATE
                ):
                    raise
                await asyncio.sleep(delay_seconds * (attempt + 1))
            except StaleProjectionError as exc:
                if (
                    graph_write_retry_disposition(
                        exc,
                        retries_used=attempt,
                        retry_limit=MAX_STALE_COMMAND_RETRIES,
                    )
                    is GraphWriteRetryDisposition.PROPAGATE
                ):
                    raise
                current_position = await self._current_position(run_id)
                if (
                    "observed_graph_position" in retry_payload
                    and not preserve_observed_graph_position
                ):
                    retry_payload["observed_graph_position"] = current_position
        raise StaleProjectionError(f"stale graph projection for run {run_id}: retry loop exhausted")

    async def _current_position(self, run_id: str) -> int:
        async with self._session_factory() as session:
            return await GraphEventStore(session).current_position(run_id)

    async def _record_gatekeeper_verdicts(
        self,
        context: GraphDispatchContext,
        projection_position: int,
        accepted_events: list[EventEnvelope],
    ) -> None:
        if self._residue_classifier is None:
            return
        current_position = projection_position
        for event in accepted_events:
            if event.event_type != "file_state_accepted":
                continue
            metadata = metadata_from_file_state_record(
                event.payload,
                max_items=self._max_gatekeeper_items_per_boundary,
            )
            if not metadata:
                continue
            verdicts = self._residue_classifier.classify(metadata)
            if not verdicts:
                continue
            result = await self._handle_command_retry_stale(
                context.run_id,
                current_position,
                "record_gatekeeper_verdicts",
                {
                    "file_state_record_id": event.payload.get("record_id"),
                    "execution_id": context.execution_id,
                    "consult_id": f"{context.execution_id}:{event.payload.get('record_id')}",
                    "verdicts": [verdict.to_payload() for verdict in verdicts],
                },
            )
            current_position = result.projection_position

    async def _dispatch_snapshot_cleanup(
        self, item: OutboxItem, *, worktree_lock_held: bool = False
    ) -> None:
        """Compatibility seam; cleanup is owned by the outbox effect."""
        await self._snapshot_cleanup.dispatch(item, worktree_lock_held=worktree_lock_held)

    async def _dispatch_managed_snapshot_cleanup(
        self,
        item: OutboxItem,
        payload: dict[str, object],
        *,
        worktree_lock_held: bool = False,
    ) -> None:
        """Compatibility seam; managed cleanup is owned by the outbox effect."""
        await self._snapshot_cleanup.dispatch_managed_snapshot_cleanup(
            item, payload, worktree_lock_held=worktree_lock_held
        )

    async def _dispatch_runner_recovery(
        self, item: OutboxItem, *, worktree_lock_held: bool = False
    ) -> None:
        """Compatibility seam; recovery restoration is owned by the effect."""
        await self._runner_recovery.dispatch(item, worktree_lock_held=worktree_lock_held)


async def reconcile_runtime(
    controller: GraphController,
    dispatcher: GraphDispatchExecutor,
    report: object,
    outbox_dispatcher: OutboxDispatcher | None = None,
) -> None:
    """Reconcile recovered active leases with in-process runtime liveness."""

    if getattr(report, "agent_dispatch_deferred", False) and outbox_dispatcher is None:
        raise ProcessQuiescenceError("deferred dispatch recovery requires its outbox dispatcher")

    # The report may contain multiple runs; reconcile each one once.  This
    # awkward-looking extraction keeps the legacy report protocol unchanged.
    run_ids = {
        str(lease["run_id"])
        for lease in [
            *cast(Any, getattr(report, "awaiting_start_ack", [])),
            *cast(Any, getattr(report, "awaiting_callback", [])),
        ]
        if isinstance(lease.get("run_id"), str)
    }
    run_ids.update(
        str(attempt["run_id"])
        for attempt in cast(Any, getattr(report, "owned_attempts", []))
        if isinstance(attempt.get("run_id"), str)
    )
    managed_by_run = {
        run_id: await dispatcher.reconcile_execution_attempts(run_id) for run_id in run_ids
    }
    for lease in [
        *cast(Any, getattr(report, "awaiting_start_ack", [])),
        *cast(Any, getattr(report, "awaiting_callback", [])),
    ]:
        execution_id = str(lease.get("execution_id", ""))
        if execution_id in managed_by_run.get(str(lease["run_id"]), set()):
            continue
        if execution_id and dispatcher.is_running(execution_id):
            continue
        run_id = str(lease["run_id"])
        lease_id = str(lease["lease_id"])
        recovery_reason = "runtime_process_missing_after_restart"
        settled_check_execution_id = None
        if getattr(report, "agent_dispatch_deferred", False):
            generation = lease.get("generation")
            node_id = str(lease.get("node_id") or "")
            if not execution_id or not isinstance(generation, int) or isinstance(generation, bool):
                raise ProcessQuiescenceError("deferred dispatch has an incomplete lease identity")
            current = await controller.read_projection(run_id)
            current_lease = leases_view(current).get(lease_id)
            if current_lease is None:
                raise ProcessQuiescenceError("deferred dispatch has no matching durable lease")
            if current_lease.state != "active":
                continue
            if (
                not node_id
                or current_lease.node_id != node_id
                or current_lease.execution_id != execution_id
                or current_lease.generation != generation
            ):
                raise ProcessQuiescenceError("deferred dispatch conflicts with its durable lease")
            if outbox_dispatcher is None:
                raise ProcessQuiescenceError("deferred dispatch requires its outbox dispatcher")
            intent = await outbox_dispatcher.agent_dispatch_item(
                run_id=run_id,
                node_id=node_id,
                lease_id=lease_id,
                execution_id=execution_id,
                generation=generation,
            )
            if (
                lease.get("classification") == "awaiting_start_ack"
                and node_states_view(current).get(node_id) == "leased"
                and execution_id not in execution_attempts_view(current)
                and intent is not None
                and intent.status == "pending"
                and intent.attempts == 0
            ):
                # Zero committed claims, not absence of a process receipt,
                # establishes that this exact outbox intent was never sent.
                continue
            if not await dispatcher.settled_check_execution(
                run_id, node_id, lease_id, execution_id, generation
            ):
                raise ProcessQuiescenceError(
                    f"execution {execution_id} has an ambiguous prior dispatch and no durable "
                    "managed ownership evidence"
                )
            recovery_reason = "check_workspace_settled_after_restart"
            settled_check_execution_id = execution_id
        delay_seconds = 0.1
        for attempt in range(MAX_STALE_COMMAND_RETRIES):
            if not await _recovered_lease_still_active(
                controller,
                run_id,
                lease_id,
                execution_id,
            ):
                break
            try:
                await controller.handle_command(
                    run_id,
                    (position := await controller.current_position(run_id)),
                    "agent_died",
                    {
                        "lease_id": lease_id,
                        "execution_id": execution_id,
                        "reason": recovery_reason,
                    },
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                        settled_check_execution_id=settled_check_execution_id,
                    ),
                )
                break
            except StaleProjectionError as exc:
                if (
                    graph_write_retry_disposition(
                        exc,
                        retries_used=attempt,
                        retry_limit=MAX_STALE_COMMAND_RETRIES - 1,
                    )
                    is GraphWriteRetryDisposition.PROPAGATE
                ):
                    raise
                continue
            except OperationalError as exc:
                if (
                    graph_write_retry_disposition(
                        exc,
                        retries_used=attempt,
                        retry_limit=MAX_STALE_COMMAND_RETRIES - 1,
                    )
                    is GraphWriteRetryDisposition.PROPAGATE
                ):
                    raise
                await asyncio.sleep(delay_seconds * (attempt + 1))
                continue
    if outbox_dispatcher is not None:
        for run_id in run_ids:
            projection = await controller.read_projection(run_id)
            allowed_kinds = (
                frozenset({"snapshot_cleanup", "runner_recovery"})
                if run_state(projection) in {"cancelled", "completed", "failed"}
                else frozenset({"runner_recovery"})
            )
            await outbox_dispatcher.dispatch_pending(run_id=run_id, allowed_kinds=allowed_kinds)
            if getattr(report, "agent_dispatch_deferred", False):
                readback = await controller.read_projection(run_id)
                if any(
                    attempt.state not in {"recovered", "finalized"}
                    for attempt in execution_attempts_view(readback).values()
                ):
                    raise ProcessQuiescenceError(
                        f"run {run_id} still has unsettled managed ownership after recovery"
                    )


async def _recovered_lease_still_active(
    controller: GraphController,
    run_id: str,
    lease_id: str,
    execution_id: str,
) -> bool:
    projection = await controller.read_projection(run_id)
    lease = leases_view(projection).get(lease_id)
    if lease is None or lease.state != "active":
        return False
    lease_execution_id = lease.execution_id
    return not isinstance(lease_execution_id, str) or lease_execution_id == execution_id


def build_graph_runtime(
    session_factory: async_sessionmaker[AsyncSession],
    clock: Any,
    id_gen: Any,
    *,
    worktree_path: str | Path,
    artifact_store: ArtifactStore,
    runner_type: AgentRunnerType,
    runner_config: dict[str, Any] | None = None,
    journal_max_bytes: int = 64 * 1024 * 1024,
    on_agent_output: Callable[[GraphDispatchContext, list[str]], Awaitable[None]] | None = None,
    on_agent_usage: Callable[[GraphDispatchContext, Any], Awaitable[None]] | None = None,
    graph_mcp_registry: "GraphMcpExecutionRegistry | None" = None,
    base_url: str = "http://localhost:8000",
    process_registry: GraphProcessRegistry | None = None,
    crash_barrier: CrashBarrier | None = None,
) -> tuple[GraphController, GraphDispatchExecutor]:
    """Assemble graph controller and dispatch executor without API imports."""

    async def agent_dispatch_admission(run_id: str) -> bool:
        from orchestrator.graph_runtime.lifecycle_acceptance import has_pending_graph_stop

        async with session_factory() as session:
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
            if run_state(projection) != "active":
                return False
            return not await has_pending_graph_stop(session, run_id)

    capability = RuntimeBoundaryCapability()
    controller = GraphController(
        session_factory,
        clock,
        id_gen,
        auto_dispatch=False,
        journal_max_bytes=journal_max_bytes,
        runtime_boundary_capability=capability,
        artifact_store=artifact_store,
        reliable_plan_rejection_recorder=ReliablePlanRejectionRecorder(
            session_factory,
            artifact_store,
            resolve_orchestrator_source_root(),
        ),
    )
    executor = GraphDispatchExecutor(
        session_factory,
        controller,
        StaticGraphAgentFactory(runner_type, runner_config),
        worktree_path=worktree_path,
        artifact_store=artifact_store,
        on_agent_output=on_agent_output,
        on_agent_usage=on_agent_usage,
        graph_mcp_registry=graph_mcp_registry,
        base_url=base_url,
        process_registry=process_registry or RunnerOwnedProcessRegistry(),
        runtime_boundary_capability=capability,
        crash_barrier=crash_barrier,
        agent_dispatch_admission=agent_dispatch_admission,
    )
    return controller, executor


def _node_payload(
    events: list[EventEnvelope], node_id: str, *, projection: GraphProjection | None = None
) -> dict[str, Any]:
    payload = node_payload_view(projection, node_id) if projection is not None else None
    result = payload if payload is not None else {"node_id": node_id}
    for event in events:
        if event.event_type != "node_created":
            continue
        if event.payload.get("node_id") == node_id:
            for key, value in event.payload.items():
                result.setdefault(key, value)
            break
    return result


def _requirements_for_node(
    projection: GraphProjection | list[EventEnvelope],
    node_id: str,
    events: list[EventEnvelope] | None = None,
) -> list[str]:
    if isinstance(projection, list):
        events = projection
        projection = rebuild_projection(events)
    _guard_no_pending_compromised_file_state_bindings(projection, node_id)
    requirements = requirements_for_node_view(projection, node_id)
    if requirements:
        return requirements

    if events:
        bound_record_ids = {
            record_id
            for port, binding in input_bindings_for_node_view(projection, node_id).items()
            if port.startswith("requirement_")
            for record_id in binding.record_ids
        }
        for event in events:
            if event.event_type != "node_created":
                continue
            requirement_node_id = event.payload.get("node_id")
            if requirement_node_id not in bound_record_ids:
                continue
            requirement_record = event.payload.get("requirement_record")
            if isinstance(requirement_record, dict):
                try:
                    record = RequirementRecord.model_validate(requirement_record)
                except ValueError:
                    continue
                requirements.append(f"{record.value.id}: {record.value.text}")
                continue
            requirement = event.payload.get("requirement")
            if isinstance(requirement, dict):
                req = cast(dict[str, Any], requirement)
                requirements.append(f"{req.get('id', requirement_node_id)}: {req.get('desc', '')}")
        if requirements:
            return requirements

    dynamic_feature = routine_snapshot_dynamic_feature_view(projection)
    if dynamic_feature is None and events:
        dynamic_feature = _dynamic_feature_from_events(events)
    if dynamic_feature is not None:
        requirement = _dynamic_feature_acceptance_requirement(dynamic_feature)
        if requirement is not None:
            return [requirement]
    return requirements


def _dynamic_feature_from_events(events: list[EventEnvelope]) -> dict[str, Any] | None:
    for event in reversed(events):
        if event.event_type != "node_created":
            continue
        snapshot = event.payload.get("snapshot")
        if isinstance(snapshot, dict):
            typed_snapshot = cast(dict[str, Any], snapshot)
            snapshot_feature = typed_snapshot.get("dynamic_feature")
            if isinstance(snapshot_feature, dict):
                return cast(dict[str, Any], snapshot_feature)
        payload_feature = event.payload.get("dynamic_feature")
        if isinstance(payload_feature, dict):
            return cast(dict[str, Any], payload_feature)
    return None


def _dynamic_feature_acceptance_requirement(
    dynamic_feature: dict[str, Any],
) -> str | None:
    content = dynamic_feature.get("feature_spec_content")
    command = dynamic_feature.get("acceptance_command")
    parts: list[str] = []
    if isinstance(content, str) and content.strip():
        parts.append(content.strip())
    if isinstance(command, str) and command.strip():
        parts.append(f"Acceptance command: {command.strip()}")
    if not parts:
        return None
    return f"dynamic_feature_acceptance: {' '.join(parts)}"


_CALLBACK_REJECTION_EVENT_TYPES = {"callback_rejected_conflict", "callback_rejected_stale"}


def _callback_has_stale_rejection(events: list[EventEnvelope]) -> bool:
    for event in events:
        if event.event_type == "callback_rejected_stale":
            return True
        if event.event_type == "callback_duplicate_returned":
            prior_result = event.payload.get("prior_result")
            if (
                isinstance(prior_result, dict)
                and cast(dict[str, Any], prior_result).get("outcome") == "callback_rejected_stale"
            ):
                return True
    return False


def _callback_conflict_reason(events: list[EventEnvelope]) -> str | None:
    # A ``callback_duplicate_returned`` event only means "we've seen this
    # idempotency key before" — the prior result it replays may itself have
    # been a rejection (historic event logs can contain duplicate-of-rejection
    # events even though current validation no longer produces them). Treating
    # a duplicate-of-rejection as success would silently swallow the original
    # conflict/staleness, so its prior_result must be inspected rather than
    # assumed to be an acceptance.
    for event in events:
        if (
            event.event_type in _CALLBACK_REJECTION_EVENT_TYPES
            or event.event_type == "command_rejected"
        ):
            reason = event.payload.get("reason")
            return (
                str(reason) if isinstance(reason, str) and reason else "unknown callback conflict"
            )
        if event.event_type == "callback_duplicate_returned":
            duplicate_reason = _duplicate_of_rejection_reason(event.payload)
            if duplicate_reason is not None:
                return duplicate_reason
    return None


def _duplicate_of_rejection_reason(payload: dict[str, Any]) -> str | None:
    prior_result = payload.get("prior_result")
    if not isinstance(prior_result, dict):
        return None
    prior = cast(dict[str, Any], prior_result)
    prior_outcome = prior.get("outcome")
    if prior_outcome not in _CALLBACK_REJECTION_EVENT_TYPES:
        return None
    prior_payload = prior.get("payload")
    reason = (
        cast(dict[str, Any], prior_payload).get("reason")
        if isinstance(prior_payload, dict)
        else None
    )
    return str(reason) if isinstance(reason, str) and reason else f"duplicate of {prior_outcome}"


def _final_audit_source_state(
    context: GraphDispatchContext, projection: GraphProjection
) -> FileStateRecord:
    """Resolve the exact accepted file state named by the active audit lease."""
    lease = leases_view(projection).get(context.lease_id)
    if (
        lease is None
        or lease.state != "active"
        or lease.node_id != context.node_id
        or lease.generation != context.lease_generation
        or lease.execution_id != context.execution_id
        or lease.base_snapshot_id != context.base_snapshot_id
    ):
        raise FinalAuditSnapshotUnavailableError("the audit lease is no longer active")
    binding = input_bindings_for_node_view(projection, context.node_id).get(
        "dynamic_feature_acceptance"
    )
    if binding is None or len(binding.record_ids) != 1:
        raise FinalAuditSnapshotUnavailableError("the final acceptance check is not uniquely bound")
    authority = final_audit_check_authority(projection, binding.record_ids[0])
    if authority is None or authority[0] != context.base_snapshot_id:
        raise FinalAuditSnapshotUnavailableError(
            "the final check has no matching accepted snapshot"
        )
    candidate = output_record_payloads_view(projection).get(authority[1])
    if not isinstance(candidate, CandidateRecord) or not candidate.task_region_id:
        raise FinalAuditSnapshotUnavailableError("the accepted candidate is unavailable")
    region = task_region_snapshot_authority_view(projection).get(candidate.task_region_id)
    accepted = region.accepted_snapshot if region is not None else None
    if accepted is None or accepted.snapshot_id != context.base_snapshot_id:
        raise FinalAuditSnapshotUnavailableError("the accepted file-state authority changed")
    if latest_accepted_snapshot_id(projection) != context.base_snapshot_id:
        raise FinalAuditSnapshotUnavailableError("the latest accepted snapshot changed")
    state = file_state_records_view(projection).get(accepted.file_state_record_id)
    if (
        state is None
        or state.snapshot_id != context.base_snapshot_id
        or state.git is None
        or not state.git.ref
        or not state.git.commit_sha
        or not state.git.tree_sha
    ):
        raise FinalAuditSnapshotUnavailableError("the accepted Git snapshot identity is incomplete")
    return state


def _verify_final_audit_source(
    worktree_path: str | Path,
    state: FileStateRecord,
    policy: FileStatePolicy,
    cache_policy: CacheAuthorityPolicy,
) -> None:
    """Reject source drift present before an auditor starts, not later mutations."""
    if state.git is None or state.snapshot_id is None:
        raise FinalAuditSnapshotUnavailableError("the accepted Git snapshot identity is incomplete")
    if not state.git.ref or not state.git.commit_sha or not state.git.tree_sha:
        raise FinalAuditSnapshotUnavailableError("the accepted Git snapshot identity is incomplete")
    try:
        verify_snapshot_ref(
            worktree_path,
            state.snapshot_id,
            expected_ref=state.git.ref,
            expected_commit_sha=state.git.commit_sha,
            expected_tree_sha=state.git.tree_sha,
        )
        status = collect_worktree_status(worktree_path, policy)
        cache_roots = derive_cache_roots(status, cache_policy)
        observed_tree = worktree_tree_against_snapshot(
            worktree_path,
            expected_commit_sha=state.git.commit_sha,
            exclude_untracked_cache_paths=[root.path for root in cache_roots],
        )
    except SnapshotSubmoduleUnsupportedError as exc:
        raise FinalAuditSnapshotUnavailableError(
            "accepted snapshot contains a submodule, which this audit cannot verify"
        ) from exc
    except (GitError, CacheScanBudgetExceededError, OSError) as exc:
        raise FinalAuditSnapshotUnavailableError(
            f"could not verify the accepted source snapshot ({type(exc).__name__})"
        ) from exc
    if observed_tree != state.git.tree_sha:
        raise FinalAuditSnapshotDriftError(
            f"accepted tree {state.git.tree_sha} differs from observed tree {observed_tree}"
        )


def _capture_runner_boundary(
    worktree_path: str | Path,
    policy: Any,
    cache_policy: Any,
    label: str | None = None,
    *,
    snapshot_id: str | None = None,
    force_include_paths: list[str] | None = None,
    observed_status: WorktreeStatus | None = None,
    accepted: AcceptedTrees = AcceptedTrees(),
    snapshot_indexes: SnapshotIndexCache | None = None,
) -> RunnerBoundaryCapture:
    """Capture a restorable tree and canonical manifest while the repository lock is held.

    The manifest intentionally describes only changed paths, while the snapshot
    contains the complete tree needed to restore a modified or deleted path.  This
    permits selective restore without claiming unrelated clean paths as execution
    output.  Changed paths are those in the status, and those that would be in it if
    the agent had committed nothing.

    ``observed_status`` is the status the caller has just read under the same
    lock. It only decides what to build; the status read after the build decides
    what is recorded and whether the capture is refused.

    Status misses what the agent committed or hid from it, so the prepared tree is
    also compared with ``accepted``. A capture that is given no accepted baseline
    cannot tell a commit made by the agent from the content it started with.
    """
    # Preserve the former internal helper shape for direct unit callers. The
    # managed runtime always passes the immutable projected cache policy.
    legacy_root_transport = label is None
    if legacy_root_transport:
        label = cast(str, cache_policy)
        from orchestrator.graph import LEGACY_CACHE_AUTHORITY_V1

        cache_policy = LEGACY_CACHE_AUTHORITY_V1
    root = Path(worktree_path)
    # Prepare the normalized output tree before observing boundary paths. The
    # entries below are read from this immutable Git tree, closing the live
    # worktree TOCTOU between manifest construction and publication.
    if snapshot_id is None:
        raise ValueError("managed runner boundary requires a deterministic snapshot id")
    with open_git_objects(root) as objects:
        initial_status = (
            observed_status
            if observed_status is not None
            else collect_worktree_status(root, policy)
        )
        initial_cache_roots = list(derive_cache_roots(initial_status, cache_policy))
        initial_classification = refuse_rejected_status(
            root, objects, initial_status, policy, accepted
        )
        # A baseline is authority state, not a cache archive. Git's `add -f` on a
        # directory recursively expands it, so force only individually approved
        # non-cache ignored files the classifier has already examined.
        approved_ignored_paths = sorted(
            entry.path
            for entry in initial_classification.paths
            if entry.source == "ignored"
            and not entry.rejected
            and entry.classification != "tool_cache"
            and (root / entry.path).is_file()
            and not (root / entry.path).is_symlink()
        )
        captured = prepare_snapshot(
            root,
            f"graph runner {label} boundary",
            snapshot_id=snapshot_id,
            force_include_paths=(
                approved_ignored_paths if label in {"baseline", "checkpoint"} else []
            )
            + (force_include_paths or []),
            # Cache-root handling is deliberately narrower than full exclusion:
            # preserve tracked source under a mixed root while dropping untracked
            # and ignored cache residue without recursively enumerating it.
            exclude_untracked_cache_paths=[cache_root.path for cache_root in initial_cache_roots],
            # The source boundary still omits disposable cache roots. Recovery
            # authority additionally retains only the existing server-generated
            # manifest/settings, so restoring a cache ancestor cannot delete them.
            preserve_worktree_metadata=label == "baseline",
            index_cache=snapshot_indexes,
        )
        # This read is evidence of what the runner left, so it is never reused. A
        # rejected path that appeared while the tree was being built stops here.
        status = collect_worktree_status(root, policy)
        refuse_rejected_status(root, objects, status, policy, accepted)
        refuse_rejected_content(root, objects, captured, status, policy, accepted)
        hidden = hidden_changes(root, objects, captured, status, policy, accepted)
        cache_roots = list(derive_cache_roots(status, cache_policy))
        boundary_items = [
            item
            for item in (
                *status.tracked_modified,
                *status.untracked,
                *status.ignored,
                *hidden.paths,
            )
            if not any(
                item.path == cache_root.path or item.path.startswith(f"{cache_root.path}/")
                for cache_root in cache_roots
            )
        ]
        path_metadata = snapshot_paths_metadata(
            objects, captured, [item.path for item in boundary_items]
        )
    entries_by_path: dict[str, RunnerBoundaryEntry] = {}
    for item in boundary_items:
        metadata = path_metadata[item.path]
        # In Git a folder is no entry of its own, so here it replaced a file.
        if metadata is None or (metadata.file_type == "directory" and item.kind == "tracked"):
            file_type = "missing"
            material = b"missing"
            fingerprint = f"sha256:{hashlib.sha256(material).hexdigest()}"
        else:
            file_type = cast(Literal["file", "directory", "symlink", "missing"], metadata.file_type)
            fingerprint = metadata.fingerprint
        entries_by_path[item.path] = RunnerBoundaryEntry(
            path=item.path,
            kind=item.kind,
            status=item.status or "modified",
            fingerprint=fingerprint,
            file_type=file_type,
        )
    entries = [entries_by_path[path] for path in sorted(entries_by_path)]
    return RunnerBoundaryCapture(
        snapshot=captured,
        entries=[entry.model_dump(mode="json") for entry in entries],
        boundary_hash=boundary_manifest_hash(
            captured.tree_sha,
            entries,
            _cache_root_status_witnesses(status, cache_policy),
            None if legacy_root_transport else cache_authority_hash(cache_policy),
        ),
        cache_roots=(
            [root.path for root in cache_roots]
            if legacy_root_transport
            else [root.model_dump(mode="json") for root in cache_roots]
        ),
        cache_status_evidence=_cache_root_status_witnesses(status, cache_policy),
        hidden=hidden,
    )


def _managed_snapshot_id(label: str, execution_id: str) -> str:
    """Return a deterministic Git-safe snapshot identifier for one boundary."""
    return hashlib.sha256(f"runner-{label}-{execution_id}".encode()).hexdigest()


def _cache_root_status_witnesses(status: Any, cache_policy: Any) -> list[dict[str, str]]:
    """Persist one deterministic observed status path for each derived root."""
    witnesses: dict[tuple[str, str], dict[str, str]] = {}
    for item in (*status.untracked, *status.ignored):
        root = first_authorized_cache_root(item, cache_policy)
        if root is not None:
            witnesses.setdefault((root.path, root.kind), {"path": item.path, "kind": item.kind})
    return [witnesses[key] for key in sorted(witnesses)]


def _guard_no_pending_compromised_file_state_bindings(
    projection: GraphProjection,
    node_id: str,
) -> None:
    """Refuse to build runtime bindings from a cleanup-pending snapshot.

    Slice 2.6+ will add richer file-state restore/consumption paths. Until
    then this is the single runtime binding read boundary: if a downstream
    node is bound to a file-state record that the projection has marked as
    compromised and still awaiting cleanup, dispatch must stop before a runner
    can consume that snapshot identity.
    """
    for binding in input_bindings_for_node_view(projection, node_id).values():
        for raw_record_id in binding.record_ids:
            record = file_state_records_view(projection).get(raw_record_id)
            if record is None:
                continue
            if record.compromised is True and record.superseded_pending is True:
                cleanup_id = record.cleanup_id
                msg = (
                    "refusing to bind compromised file-state record "
                    f"{raw_record_id} for node {node_id}"
                )
                if isinstance(cleanup_id, str) and cleanup_id:
                    msg = f"{msg}; cleanup pending: {cleanup_id}"
                raise CompromisedFileStateError(msg)


async def _execute_check_command(
    context: GraphDispatchContext,
    store: ArtifactStore,
    *,
    worktree_boundary: Callable[..., Awaitable[Any]] | None = None,
    process_group_signaler: Callable[[int, int], None] | None = None,
    ownership: CheckWorkspaceOwnership | None = None,
) -> dict[str, Any]:
    command_definition = _check_command_definition(
        context.node_payload,
        context.graph_events,
        context.graph_projection,
    )
    invocation, command_text, shell = _check_invocation(command_definition)
    timeout_seconds = _check_timeout_seconds(command_definition)
    lease = leases_view(context.graph_projection).get(context.lease_id)
    if context.node_payload.get("semantic_stage") == "final_acceptance" and (
        lease is None
        or lease.state != "active"
        or lease.node_id != context.node_id
        or lease.generation != context.lease_generation
        or lease.execution_id != context.execution_id
        or lease.base_snapshot_id != context.base_snapshot_id
    ):
        raise CheckCommandBindingError(
            node_id=context.node_id,
            binding="candidate_file_state",
            detail="final acceptance requires the exact active lease identity and snapshot",
            code="invalid_command_definition",
        )
    snapshot = _bound_file_state_snapshot(context)
    claimed_snapshot_ids: set[str] = set()
    if lease is not None:
        claimed_snapshot_ids = {
            claim.snapshot_id
            for claim in lease.resource_claims
            if claim.mode == "read" and claim.snapshot_id is not None
        }
    if (
        context.node_payload.get("semantic_stage") == "final_acceptance"
        and (snapshot is None or context.base_snapshot_id != snapshot[0])
    ) or (
        claimed_snapshot_ids
        and (
            snapshot is None
            or claimed_snapshot_ids != {snapshot[0]}
            or context.base_snapshot_id != snapshot[0]
        )
    ):
        raise CheckCommandBindingError(
            node_id=context.node_id,
            binding="candidate_file_state",
            detail="leased snapshot read does not match the exact accepted check snapshot",
            code="invalid_command_definition",
        )
    identity = _accepted_snapshot_git_identity(context, snapshot)
    expected_commit_sha = identity[0] if identity is not None else None
    if snapshot is not None and expected_commit_sha is None:
        raise CheckCommandBindingError(
            node_id=context.node_id,
            binding="candidate_file_state",
            detail="bound snapshot check requires an accepted commit identity",
            code="invalid_command_definition",
        )
    execution = await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=context.worktree_path,
            invocation=invocation,
            command_text=command_text,
            shell=shell,
            timeout_seconds=timeout_seconds,
            snapshot_id=snapshot[0] if snapshot is not None else None,
            snapshot_ref=snapshot[1] if snapshot is not None else None,
            expected_commit_sha=expected_commit_sha,
            expected_tree_sha=identity[1] if identity is not None else None,
        ),
        store,
        worktree_boundary=worktree_boundary,
        process_group_signaler=process_group_signaler,
        ownership=ownership,
    )
    if context.node_payload.get("semantic_stage") == "final_acceptance":
        _final_file_state, final_report = _authoritative_final_acceptance_snapshot(context)
        candidate_id = final_report.candidate_id
    else:
        candidate_id = _candidate_id_for_check(context)
    task_region_id = str(context.node_payload.get("task_region_id") or context.node_id)
    attempt_number = int(context.node_payload.get("attempt_number", 0))
    command_id = str(command_definition.get("id") or context.node_id)
    value: dict[str, Any] = {
        "status": execution.status,
        "classification": execution.classification,
        "command_id": command_id,
        "command_binding": command_definition.get("command_binding")
        or context.node_payload.get("command_binding"),
        "command_text": command_text,
        "command": command_definition,
        "worktree_path": context.worktree_path,
        "source_worktree_path": context.worktree_path,
        "execution_worktree_path": execution.worktree.path,
        "base_snapshot_id": context.base_snapshot_id,
        "execution_snapshot_id": execution.worktree.snapshot_id,
        "execution_snapshot_ref": execution.worktree.snapshot_ref,
        "execution_id": context.execution_id,
        "exit_code": execution.exit_code,
        "duration_ms": execution.duration_ms,
        "stdout_tail": execution.stdout_tail,
        "stdout_ref": execution.stdout_ref,
        "stderr_tail": execution.stderr_tail,
        "stderr_ref": execution.stderr_ref,
        "stdout_truncated": execution.stdout_ref is not None,
        "stderr_truncated": execution.stderr_ref is not None,
        "timeout_seconds": timeout_seconds,
        "environment_policy": {
            "cwd": execution.worktree.path,
            "env": "inherited",
            "shell": shell,
            "source_worktree_path": context.worktree_path,
            "snapshot_id": execution.worktree.snapshot_id,
            "dependency_provisioning": [
                {
                    "package_dir": result.package_dir,
                    "strategy": result.strategy,
                    "status": result.status,
                    "detail": result.detail,
                }
                for result in execution.dependency_provisioning
            ],
        },
        "source": command_definition.get("source") or "node_command_definition",
    }
    record_payload = _add_evaluated_record_citations(
        {
            "record_id": f"check-{context.execution_id}",
            "record_kind": "output",
            "record_type": "check_result",
            "producer_node_id": context.node_id,
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": candidate_id,
            "task_region_id": task_region_id,
            "attempt_number": attempt_number,
            "value": value,
        },
        _evaluated_record_citations(context),
        value=True,
    )
    record = CheckResultRecord.model_validate(record_payload).model_dump(mode="json")
    return await _externalize_check_result_to_event_budget(
        record,
        stdout=execution.stdout_output,
        stderr=execution.stderr_output,
        store=store,
        context=context,
        worktree_boundary=worktree_boundary,
    )


async def _externalize_check_result_to_event_budget(
    record: dict[str, Any],
    *,
    stdout: str,
    stderr: str,
    store: ArtifactStore,
    context: GraphDispatchContext,
    worktree_boundary: Callable[..., Awaitable[Any]] | None,
) -> dict[str, Any]:
    """Externalize an inline stream if its durable record would exceed the event cap."""
    value = cast(dict[str, Any], record["value"])
    timestamp = (
        context.graph_events[-1].timestamp
        if context.graph_events
        else datetime.fromtimestamp(0).astimezone()
    )
    while True:
        durable_payload = dict(record)
        durable_payload.update(
            {
                "schema_version": 1,
                "producer_port": record["port"],
                "run_id": context.run_id,
                "created_at": timestamp.isoformat(),
                "graph_position": max(context.graph_position + 3, 9_223_372_036_854_775_807),
                "payload": dict(value),
            }
        )
        candidate = EventEnvelope(
            event_id="e" * 64,
            run_id=context.run_id,
            position=9_223_372_036_854_775_807,
            event_type="output_record_accepted",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            causation_id="submit_callback",
            timestamp=timestamp,
            payload=durable_payload,
        )
        if len(candidate.model_dump_json().encode("utf-8")) + 256 <= MAX_EVENT_ENVELOPE_BYTES:
            return record

        inline_streams = [
            ("stdout", stdout),
            ("stderr", stderr),
        ]
        inline_streams = [
            (name, output)
            for name, output in inline_streams
            if value[f"{name}_ref"] is None and output
        ]
        if not inline_streams:
            raise ValueError("check result metadata exceeds the graph event envelope limit")
        name, output = max(inline_streams, key=lambda item: len(item[1].encode("utf-8")))
        tail, ref = await externalize_output(
            output,
            store,
            worktree_boundary=worktree_boundary,
            force=True,
        )
        value[f"{name}_tail"] = tail
        value[f"{name}_ref"] = ref.model_dump(mode="json") if ref is not None else None
        value[f"{name}_truncated"] = ref is not None
        record = CheckResultRecord.model_validate(record).model_dump(mode="json")
        value = cast(dict[str, Any], record["value"])


def _accepted_snapshot_git_identity(
    context: GraphDispatchContext, snapshot: tuple[str, str] | None
) -> tuple[str, str | None] | None:
    if snapshot is None:
        return None
    if context.node_payload.get("semantic_stage") == "final_acceptance":
        # Final acceptance cites the verification evidence for every batch, but
        # it executes only the final batch's validated file state. Derive its
        # Git identity from that authority, not the wider historical closure.
        file_state, _report = _authoritative_final_acceptance_snapshot(context)
        git = file_state.git
        if (
            file_state.snapshot_id != snapshot[0]
            or git is None
            or git.ref != snapshot[1]
            or not git.commit_sha
            or not git.tree_sha
        ):
            return None
        return git.commit_sha, git.tree_sha
    records = file_state_records_view(context.graph_projection)
    identities: set[tuple[str, str | None]] = set()
    for record_id in _evaluated_record_citations(context).get("file_state_record_ids", []):
        record = records.get(record_id)
        if (
            record is not None
            and record.snapshot_id == snapshot[0]
            and record.git is not None
            and record.git.ref == snapshot[1]
            and record.git.commit_sha is not None
        ):
            identities.add((record.git.commit_sha, record.git.tree_sha))
        else:
            return None
    return next(iter(identities)) if len(identities) == 1 else None


def _bound_file_state_snapshot(context: GraphDispatchContext) -> tuple[str, str] | None:
    if context.node_payload.get("semantic_stage") == "final_acceptance":
        record, _report = _authoritative_final_acceptance_snapshot(context)
        snapshot_id = record.snapshot_id
        snapshot_ref = record.git.ref if record.git is not None else None
        if not isinstance(snapshot_id, str) or not isinstance(snapshot_ref, str):
            raise ValueError(
                "final acceptance requires an exact published file-state snapshot identity"
            )
        return snapshot_id, snapshot_ref
    citations = _evaluated_record_citations(context)
    file_state_record_ids = citations.get("file_state_record_ids", [])
    candidate_record_ids = citations.get("candidate_record_ids", [])
    accepted_records = output_record_payloads_view(context.graph_projection)
    accepted_candidates = [
        record
        for record_id in candidate_record_ids
        if isinstance((record := accepted_records.get(record_id)), CandidateRecord)
    ]
    if accepted_candidates:
        candidate_file_state_ids = {
            file_state_id
            for candidate in accepted_candidates
            for file_state_id in candidate.file_state_record_ids
        }
        candidate_file_state_ids.update(
            candidate.file_state_record_id
            for candidate in accepted_candidates
            if candidate.file_state_record_id is not None
        )
        if len(candidate_file_state_ids) != 1:
            raise CheckCommandBindingError(
                node_id=context.node_id,
                binding="candidate_file_state",
                detail="acceptance-contributing check requires an exact published file-state snapshot",
                code="invalid_command_definition",
            )
        expected_file_state_id = next(iter(candidate_file_state_ids))
        if file_state_record_ids.count(expected_file_state_id) != 1:
            raise CheckCommandBindingError(
                node_id=context.node_id,
                binding="candidate_file_state",
                detail="check must cite its candidate's exact file-state snapshot",
                code="invalid_command_definition",
            )
        state_record = file_state_records_view(context.graph_projection).get(expected_file_state_id)
        snapshot_id = state_record.snapshot_id if state_record is not None else None
        snapshot_ref = (
            state_record.git.ref
            if state_record is not None and state_record.git is not None
            else None
        )
        if not isinstance(snapshot_id, str) or not isinstance(snapshot_ref, str):
            raise CheckCommandBindingError(
                node_id=context.node_id,
                binding="candidate_file_state",
                detail="acceptance-contributing check requires an exact published file-state snapshot",
                code="invalid_command_definition",
            )
        return snapshot_id, snapshot_ref
    if not file_state_record_ids:
        return None
    records = file_state_records_view(context.graph_projection)
    snapshots: set[tuple[str, str]] = set()
    for record_id in file_state_record_ids:
        record = records.get(record_id)
        snapshot_id = record.snapshot_id if record is not None else None
        snapshot_ref = record.git.ref if record is not None and record.git is not None else None
        if not isinstance(snapshot_id, str) or not isinstance(snapshot_ref, str):
            raise CheckCommandBindingError(
                node_id=context.node_id,
                binding="candidate_file_state",
                detail="cited file state requires an exact published snapshot identity",
                code="invalid_command_definition",
            )
        snapshots.add((snapshot_id, snapshot_ref))
    if len(snapshots) != 1:
        raise CheckCommandBindingError(
            node_id=context.node_id,
            binding="candidate_file_state",
            detail="cited file states do not identify the same exact snapshot",
            code="invalid_command_definition",
        )
    return next(iter(snapshots))


def _authoritative_final_acceptance_snapshot(
    context: GraphDispatchContext,
) -> tuple[FileStateRecord, VerificationReportRecord]:
    return authoritative_final_acceptance_snapshot(context.graph_projection, context.node_id)


def _check_command_definition(
    node: dict[str, Any],
    events: list[EventEnvelope],
    projection: GraphProjection | None = None,
) -> dict[str, Any]:
    command_definition = validate_check_command_binding(node, events, projection=projection)
    if command_definition is None:
        msg = "check node missing command_definition"
        raise ValueError(msg)
    return command_definition


def _check_invocation(command_definition: dict[str, Any]) -> tuple[str | list[str], str, bool]:
    invocation = check_command_invocation(command_definition)
    if invocation is not None:
        return invocation

    msg = "check command_definition requires non-empty argv or cmd"
    raise ValueError(msg)


def _check_timeout_seconds(command_definition: dict[str, Any]) -> float:
    raw_timeout = command_definition.get("timeout_seconds")
    if isinstance(raw_timeout, int | float) and not isinstance(raw_timeout, bool):
        if raw_timeout > 0:
            return float(raw_timeout)
    return float(DEFAULT_CHECK_TIMEOUT_SECONDS)


def _payload_hash(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _payload_int(payload: dict[str, object], key: str) -> int:
    value = payload[key]
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    msg = f"payload field {key} must be int-compatible"
    raise TypeError(msg)


def _work_mode(value: object) -> Literal["implementation", "oversight"]:
    return "oversight" if value == "oversight" else "implementation"


def _consume_task_exception(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    task.exception()
