"""Decision-v1 submission orchestration and durable rejection evidence."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal, Protocol, cast, overload

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import ArtifactStore
from orchestrator.artifacts import ArtifactIntegrityError, ArtifactNotFoundError
from orchestrator.config import FailureDiagnostic
from orchestrator.git import PreparedSnapshot, SnapshotResult
from orchestrator.graph import (
    BoundaryValidationError,
    CacheAuthorityPolicy,
    EventEnvelope,
    FileStateRecord,
    FileStatePolicy,
    Actor,
    ActorKind,
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionSubmissionEnvelope,
    DecisionSubmissionRequest,
    FakeClock,
    GraphProjection,
    MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT,
    PatchCommandContext,
    SequentialIdGenerator,
    WorktreeStatus,
    apply_command,
    callback_payload_identity,
    canonical_callback_payload_bytes,
    canonical_decision_answer,
    canonical_decision_answer_hash,
    compile_decision,
    compile_implementation_plan,
    decision_answer_schema_for_node,
    validate_decision_requirement_aliases,
    is_decision_family_name,
    execution_attempts_view,
    resolve_decision_applicability,
    resolve_decision_context,
    routine_snapshot_dynamic_feature_view,
)
from orchestrator.graph_runtime.controller import GraphCommandResult
from orchestrator.graph_runtime.crash_barrier import CrashBarrier, CrashBarrierObservation
from orchestrator.graph_runtime.errors import (
    CompromisedFileStateError,
    DecisionAnswerBudgetExhaustedError,
    DecisionAnswerDeliveryConflictError,
    DecisionBindingConflictError,
    StaleProjectionError,
    SubmissionCallbackConflictError,
    SubmissionQualityGateError,
    classify_failure,
    SubmissionExecutionIdentityError,
    validate_submission_execution_identity,
)
from orchestrator.graph_runtime.file_state import (
    HiddenChanges,
    WorktreeFileStateBaseline,
    capture_file_state_boundary,
    file_state_output_record,
)
from orchestrator.graph_runtime.gate_ownership import GateOwnership
from orchestrator.graph_runtime.rejection_evidence import (
    DecisionAnswerReceiptArtifact,
    DecisionAnswerReceiptPublicRef,
    DecisionAnswerRejectionOutcome,
    capture_decision_answer_receipt,
    resolve_orchestrator_source_root,
)
from orchestrator.graph_runtime.submission_gate import (
    SubmissionGateBaseline,
    SubmissionGateCommandResult,
    SubmissionGateReport,
    bind_submission_gate_witness,
    enforce_submission_quality_gate,
    submission_gate_commands_from_baseline,
)
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmissionRejectionCategory,
    SubmissionRejectionEvidence,
)

logger = logging.getLogger(__name__)


class DecisionSubmissionContext(Protocol):
    @property
    def run_id(self) -> str: ...
    @property
    def node_id(self) -> str: ...
    @property
    def node_payload(self) -> dict[str, Any]: ...
    @property
    def worktree_path(self) -> str: ...
    @property
    def lease_id(self) -> str: ...
    @property
    def lease_generation(self) -> int: ...
    @property
    def execution_id(self) -> str: ...
    @property
    def base_snapshot_id(self) -> str: ...
    @property
    def dispatch_event_id(self) -> str: ...
    @property
    def cache_authority_hash(self) -> str: ...
    @property
    def graph_projection(self) -> GraphProjection: ...
    @property
    def graph_position(self) -> int: ...


class ProjectionReader(Protocol):
    async def read_projection(self, run_id: str) -> GraphProjection: ...


class RunnerBoundaryResult(Protocol):
    @property
    def snapshot(self) -> PreparedSnapshot: ...
    @property
    def entries(self) -> list[dict[str, str]]: ...
    @property
    def boundary_hash(self) -> str: ...
    @property
    def cache_roots(self) -> list[dict[str, str] | str]: ...
    @property
    def cache_status_evidence(self) -> list[dict[str, str]]: ...
    @property
    def hidden(self) -> HiddenChanges: ...


class WorktreeBoundary(Protocol):
    @overload
    async def __call__[Result](
        self,
        operation: Callable[..., Awaitable[Result]],
        /,
        *args: object,
        lock_held: bool = False,
        offload: Literal[False],
        **kwargs: object,
    ) -> Result: ...
    @overload
    async def __call__[Result](
        self,
        operation: Callable[..., Result],
        /,
        *args: object,
        lock_held: bool = False,
        offload: Literal[True] = True,
        **kwargs: object,
    ) -> Result: ...


class DecisionSubmissionRuntime[Context: DecisionSubmissionContext](Protocol):
    worktree_execution_lock: asyncio.Lock
    file_state_baselines: Mapping[str, WorktreeFileStateBaseline]

    @property
    def controller(self) -> ProjectionReader: ...

    artifact_store: ArtifactStore
    session_factory: async_sessionmaker[AsyncSession]
    crash_barrier: CrashBarrier

    def read_submission_acknowledgement(
        self, context: Context
    ) -> Awaitable[SubmissionAcknowledgement | None]: ...
    def resolve_staged_callback_payload(
        self, run_id: str, execution_id: str, *, worktree_lock_held: bool
    ) -> Awaitable[dict[str, Any]]: ...
    @property
    def run_worktree_boundary(self) -> WorktreeBoundary: ...
    def load_submission_gate_baseline(
        self, context: Context
    ) -> Awaitable[SubmissionGateBaseline]: ...
    def submission_gate_ownership(
        self, context: Context, *, base_tree_sha: str, candidate_tree_sha: str
    ) -> GateOwnership: ...
    def persist_submission_gate_failure(
        self,
        context: Context,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> Awaitable[str | None]: ...
    def persist_submission_gate_audit(
        self,
        context: Context,
        *,
        phase: str,
        base_tree_sha: str,
        candidate_tree_sha: str,
        status: str,
        failure_fingerprint: str | None,
        report: dict[str, Any],
    ) -> Awaitable[str]: ...
    def handle_command_retry_stale(
        self,
        run_id: str,
        observed_position: int,
        command_name: str,
        payload: dict[str, Any],
        *,
        preserve_observed_graph_position: bool = False,
    ) -> Awaitable[GraphCommandResult]: ...
    def current_position(self, run_id: str) -> Awaitable[int]: ...
    def submission_contract(self, context: Context) -> SubmissionContract | None: ...
    def semantic_output_records(
        self, context: Context, args: dict[str, Any]
    ) -> list[dict[str, object]]: ...
    def output_records_for_submit(
        self, context: Context, grades: list[Any]
    ) -> list[dict[str, Any]]: ...
    def requires_submission_quality_gate(self, context: Context) -> bool: ...
    def authority_file_state_policy(self, context: Context) -> FileStatePolicy: ...
    def authority_cache_policy(self, context: Context) -> CacheAuthorityPolicy: ...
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
    ) -> RunnerBoundaryResult: ...
    def managed_snapshot_id(self, kind: str, execution_id: str) -> str: ...
    def callback_conflict_reason(self, events: list[EventEnvelope]) -> str | None: ...
    def callback_has_stale_rejection(self, events: list[EventEnvelope]) -> bool: ...
    def publish_snapshot(
        self, worktree_path: str | Path, prepared: PreparedSnapshot
    ) -> SnapshotResult: ...
    def crash_barrier_observation(
        self, context: Context, *, point: str, attempt_state: str
    ) -> CrashBarrierObservation: ...


def submission_delivery_id(submission: SubmissionInvocation) -> str:
    """Return the stable ingress identity shared by managed submission families."""
    return hashlib.sha256(
        "\x00".join(
            (
                submission.execution_id,
                submission.answer_attempt_id,
                submission.transport_channel,
                submission.transport_session_id,
                submission.transport_request_id,
            )
        ).encode("utf-8")
    ).hexdigest()


def _decision_answer_payload_hash(arguments: dict[str, Any] | None) -> str:
    return hashlib.sha256(canonical_callback_payload_bytes(arguments)).hexdigest()


def decision_answer_rejection_is_countable(error: BaseException) -> bool:
    """Return whether an ingress error is a semantic answer rejection."""
    if isinstance(error, SubmissionQualityGateError):
        report = error.report
        return (
            isinstance(report, SubmissionGateCommandResult)
            and report.failure_category == "candidate_check_failure"
        )
    if isinstance(
        error,
        CompromisedFileStateError
        | StaleProjectionError
        | DecisionBindingConflictError
        | DecisionAnswerBudgetExhaustedError
        | DecisionAnswerDeliveryConflictError
        | SubmissionCallbackConflictError,
    ):
        return False
    cause = error.__cause__
    while cause is not None:
        if isinstance(
            cause,
            StaleProjectionError
            | DecisionBindingConflictError
            | DecisionAnswerDeliveryConflictError
            | SubmissionCallbackConflictError,
        ):
            return False
        cause = cause.__cause__
    return True


DECISION_ANSWER_REJECTION_BUDGET = MAX_SUBMISSION_REJECTIONS_PER_ATTEMPT


class DecisionSubmissionOrchestrator[Context: DecisionSubmissionContext]:
    """Owns the decision-v1 ingress, staging, and rejection receipt protocol."""

    def __init__(self, runtime: DecisionSubmissionRuntime[Context]) -> None:
        self.runtime = runtime

    async def prepare_rejection(
        self,
        context: Context,
        submission: SubmissionInvocation,
        error: ValueError,
        *,
        detail: str,
        rejection_category: str,
        rejection_evidence: SubmissionRejectionEvidence,
    ) -> Any:
        """Persist bounded decision rejection evidence before acknowledgement."""
        protected_evidence_refs = (
            (rejection_evidence.durable_audit_reference,)
            if rejection_evidence.durable_audit_reference is not None
            else ()
        )
        failure_diagnostic = classify_failure(
            error,
            protected_evidence_refs=protected_evidence_refs,
        )
        current_projection = await self.runtime.controller.read_projection(context.run_id)
        current_attempt = execution_attempts_view(current_projection).get(context.execution_id)
        if current_attempt is None or current_attempt.state == "baseline_captured":
            observed_rejections = (
                len(current_attempt.decision_answer_rejections)
                if current_attempt is not None
                else 0
            )
            if observed_rejections + 1 >= DECISION_ANSWER_REJECTION_BUDGET:
                failure_diagnostic = classify_failure(
                    DecisionAnswerBudgetExhaustedError(
                        execution_id=context.execution_id,
                        budget=DECISION_ANSWER_REJECTION_BUDGET,
                        observed=observed_rejections + 1,
                    ),
                    protected_evidence_refs=protected_evidence_refs,
                )
            receipt_ref, incomplete_reason = await self.capture_rejection_receipt(
                context,
                submission,
                detail,
                rejection_category=cast(SubmissionRejectionCategory, rejection_category),
                rejection_evidence=rejection_evidence,
                failure_diagnostic=failure_diagnostic,
                candidate_tree_sha=cast(str | None, getattr(error, "candidate_tree_sha", None)),
                admission_rejected=isinstance(error, SubmissionExecutionIdentityError),
            )
            if receipt_ref is not None:
                protected_evidence_refs = (
                    *protected_evidence_refs,
                    f"artifact:{receipt_ref.content_hash}",
                )
            elif incomplete_reason is not None:
                protected_evidence_refs = (
                    *protected_evidence_refs,
                    f"evidence:decision-answer-receipt-{incomplete_reason}",
                )
            failure_diagnostic = failure_diagnostic.model_copy(
                update={"protected_evidence_refs": protected_evidence_refs}
            )
            await self.record_rejection(
                context,
                submission,
                _decision_answer_payload_hash(submission.arguments),
                failure_diagnostic,
                receipt_ref=receipt_ref,
                rejection_evidence=rejection_evidence,
            )
        return failure_diagnostic

    async def capture_rejection_receipt(
        self,
        context: Context,
        submission: SubmissionInvocation,
        response: str,
        *,
        rejection_category: SubmissionRejectionCategory,
        rejection_evidence: SubmissionRejectionEvidence,
        failure_diagnostic: FailureDiagnostic,
        candidate_tree_sha: str | None,
        admission_rejected: bool = False,
    ) -> tuple[DecisionAnswerReceiptPublicRef | None, str | None]:
        """Capture rejected ingress facts without changing the rejection outcome."""
        try:
            applicability = resolve_decision_applicability(
                context.graph_projection, context.node_id
            )
            if applicability is None or not is_decision_family_name(applicability.family):
                return None, "applicability-unavailable"
            resolved = resolve_decision_context(context.graph_projection, context.node_id)
            schema_id, schema_version, schema_sha256, _schema = decision_answer_schema_for_node(
                context.graph_projection, context.node_id
            )
            decision_request_id = (
                "decision-request-"
                + hashlib.sha256(
                    f"{context.dispatch_event_id}\x00{context.execution_id}".encode("utf-8")
                ).hexdigest()[:24]
            )
            context_payload = resolved.protected_question_context()
            context_bytes = canonical_callback_payload_bytes(context_payload)
            context_hash, _ = callback_payload_identity(context_payload)
            async with self.runtime.artifact_store.publication():
                context_ref = await self.runtime.artifact_store.put(
                    context_bytes,
                    media_type="application/json",
                    encoding="utf-8",
                )
            if context_ref.content_hash != context_hash:
                return None, "context-hash-mismatch"
            request_model = DecisionSubmissionRequest(
                decision_request_id=decision_request_id,
                execution_id=context.execution_id,
                routine_snapshot_record_id=resolved.routine_snapshot_record_id,
                interaction_contract="decision-v1",
                answer_schema_id=schema_id,
                answer_schema_version=schema_version,
                answer_schema_sha256=schema_sha256,
                compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
                question_context_ref=context_ref,
                question_context_sha256=context_hash,
                bound_inputs=resolved.bound_inputs,
            )
            rejection_phase: Literal[
                "execution_admission", "answer_validation", "candidate_check"
            ] = (
                "execution_admission"
                if admission_rejected
                else "candidate_check"
                if rejection_category == "candidate_check_failed"
                else "answer_validation"
            )
            receipt_answer: dict[str, Any] | None = None
            if rejection_phase == "candidate_check":
                raw_submission = submission.arguments
                if not isinstance(raw_submission, dict):
                    return None, "candidate-answer-unavailable"
                raw_outputs_value = raw_submission.get("outputs")
                if not isinstance(raw_outputs_value, dict):
                    return None, "candidate-answer-unavailable"
                raw_outputs = cast(dict[str, Any], raw_outputs_value)
                output_port = applicability.output_port
                raw_answer = raw_outputs.get(output_port)
                if not isinstance(raw_answer, dict):
                    return None, "candidate-answer-unavailable"
                receipt_answer = {
                    output_port: canonical_decision_answer(
                        cast(Any, applicability.family),
                        cast(dict[str, Any], raw_answer),
                    ),
                    **{port: value for port, value in raw_outputs.items() if port != output_port},
                }
            rejection_outcome = DecisionAnswerRejectionOutcome(
                phase=rejection_phase,
                invocation=submission if admission_rejected else None,
                submitted_answer_sha256=_decision_answer_payload_hash(submission.arguments),
                failure_diagnostic=failure_diagnostic,
                rejection_category=rejection_category,
                rejection_evidence=rejection_evidence,
                candidate_tree_sha=(
                    candidate_tree_sha if rejection_phase == "candidate_check" else None
                ),
            )
            return await capture_decision_answer_receipt(
                artifact_store=self.runtime.artifact_store,
                session_factory=self.runtime.session_factory,
                run_id=context.run_id,
                worktree_path=resolve_orchestrator_source_root(),
                status="rejected",
                answer_family=cast(Any, applicability.family),
                request=submission.arguments,
                response=response or "submission rejected",
                answer=receipt_answer,
                question_context=context_payload,
                request_model=request_model,
                answer_attempt_id=submission.answer_attempt_id,
                delivery_id=submission_delivery_id(submission),
                graph_position=context.graph_position,
                node_id=context.node_id,
                rejection_outcome=rejection_outcome,
            ), None
        except (
            ArtifactIntegrityError,
            ArtifactNotFoundError,
            BoundaryValidationError,
            OSError,
            ValueError,
        ):
            logger.debug(
                "could not capture decision answer rejection receipt",
                exc_info=True,
            )
            return None, "capture-failed"

    async def record_rejection(
        self,
        context: Context,
        submission: SubmissionInvocation,
        answer_sha256: str,
        failure_diagnostic: FailureDiagnostic,
        *,
        receipt_ref: DecisionAnswerReceiptPublicRef | None = None,
        rejection_evidence: SubmissionRejectionEvidence | None = None,
    ) -> None:
        result = await self.runtime.handle_command_retry_stale(
            context.run_id,
            await self.runtime.current_position(context.run_id),
            "record_decision_answer_rejection",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "answer_attempt_id": submission.answer_attempt_id,
                "delivery_id": submission_delivery_id(submission),
                "transport_channel": submission.transport_channel,
                "transport_session_id": submission.transport_session_id,
                "transport_request_id": submission.transport_request_id,
                "answer_sha256": answer_sha256,
                "failure_diagnostic": failure_diagnostic.model_dump(mode="json"),
                "decision_answer_receipt_ref": (
                    receipt_ref.artifact_ref.model_dump(mode="json")
                    if receipt_ref is not None
                    else None
                ),
                "rejection_evidence": (
                    rejection_evidence.model_dump(mode="json")
                    if rejection_evidence is not None
                    else None
                ),
            },
        )
        reason = self.runtime.callback_conflict_reason(result.events)
        if reason == "submission rejection allowance exhausted":
            projection = await self.runtime.controller.read_projection(context.run_id)
            attempt = execution_attempts_view(projection).get(context.execution_id)
            raise DecisionAnswerBudgetExhaustedError(
                execution_id=context.execution_id,
                budget=DECISION_ANSWER_REJECTION_BUDGET,
                observed=(
                    len(attempt.decision_answer_rejections)
                    if attempt is not None
                    else DECISION_ANSWER_REJECTION_BUDGET
                ),
            )
        if reason is not None:
            raise DecisionAnswerDeliveryConflictError(
                f"decision answer rejection could not be recorded: {reason}"
            )

    async def submit(
        self,
        context: Context,
        submission: dict[str, Any] | SubmissionInvocation | None,
        *,
        worktree_lock_held: bool | None = None,
        on_existing_receipt: Callable[[], None] | None = None,
    ) -> SubmissionAcknowledgement:
        """Validate, dry-run, and stage one decision answer without publishing effects."""
        if worktree_lock_held is None:
            worktree_lock_held = context.execution_id in self.runtime.file_state_baselines
        if not worktree_lock_held:
            async with self.runtime.worktree_execution_lock:
                return await self.submit(
                    context,
                    submission,
                    worktree_lock_held=True,
                    on_existing_receipt=on_existing_receipt,
                )
        if not isinstance(submission, SubmissionInvocation):
            raise ValueError("decision-v1 submit requires trusted transport delivery identity")
        validate_submission_execution_identity(submission.execution_id, context.execution_id)
        args = submission.arguments
        answer_sha256 = _decision_answer_payload_hash(args)
        delivery_id = submission_delivery_id(submission)
        current_projection = await self.runtime.controller.read_projection(context.run_id)
        current_attempt = execution_attempts_view(current_projection).get(context.execution_id)
        if current_attempt is not None:
            existing_rejection = next(
                (
                    item
                    for item in current_attempt.decision_answer_rejections
                    if item.delivery_id == delivery_id
                ),
                None,
            )
            if existing_rejection is not None:
                if existing_rejection.answer_sha256 != answer_sha256:
                    raise DecisionAnswerDeliveryConflictError(
                        "a trusted decision delivery identity carried different answer content"
                    )
                rejection_evidence = existing_rejection.rejection_evidence
                receipt_ref = existing_rejection.decision_answer_receipt_ref
                if receipt_ref is not None and rejection_evidence is None:
                    try:
                        receipt_bytes = await self.runtime.artifact_store.read(receipt_ref)
                        receipt = DecisionAnswerReceiptArtifact.model_validate_json(receipt_bytes)
                        outcome = receipt.rejection_outcome
                        if outcome is not None:
                            rejection_evidence = outcome.rejection_evidence
                    except (ArtifactIntegrityError, ArtifactNotFoundError, ValueError):
                        # Keep the original durable diagnostic if protected
                        # receipt bytes are unavailable; do not invent evidence.
                        pass
                raise SubmissionRejectedError(
                    SubmissionAcknowledgement(
                        disposition="rejected",
                        message=(
                            rejection_evidence.final_diagnostic
                            if rejection_evidence is not None
                            else existing_rejection.failure_diagnostic.message
                        ),
                        execution_id=context.execution_id,
                        rejection_category=(
                            rejection_evidence.category if rejection_evidence is not None else None
                        ),
                        rejection_evidence=rejection_evidence,
                        failure_diagnostic=existing_rejection.failure_diagnostic,
                    )
                )
        if not isinstance(args, dict) or set(args) != {"outputs"}:
            raise ValueError("decision submit requires exactly the outputs object")
        raw_outputs = args.get("outputs")
        if not isinstance(raw_outputs, dict):
            raise ValueError("decision submit requires exactly one typed output")
        typed_outputs = cast(dict[str, Any], raw_outputs)
        semantic_records: list[dict[str, object]] = []
        applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
        if applicability is None or not is_decision_family_name(applicability.family):
            raise ValueError("decision submit family is not activated")
        output_port = applicability.output_port
        if applicability.family == "work_result":
            contract = self.runtime.submission_contract(context)
            if contract is None:
                raise ValueError("worker result has no typed submission contract")
            declared = {item.port for item in contract.outputs if item.content_json_schema}
            unknown = sorted(set(typed_outputs) - declared)
            missing = sorted(
                item.port
                for item in contract.outputs
                if item.required and item.content_json_schema and item.port not in typed_outputs
            )
            if unknown:
                raise ValueError(f"decision submit has unknown output ports={unknown}")
            if missing:
                raise ValueError(f"decision submit missing required output ports={missing}")
        elif set(typed_outputs) != {output_port}:
            raise ValueError(f"decision submit requires exactly outputs.{output_port}")
        raw_decision = typed_outputs[output_port]
        if not isinstance(raw_decision, dict):
            raise ValueError(f"outputs.{output_port} must be an object")
        if applicability.family in {"implementation_plan", "correction_decision", "batch_decision"}:
            validate_decision_requirement_aliases(
                context.graph_projection, context.node_id, cast(dict[str, Any], raw_decision)
            )
        canonical = canonical_decision_answer(
            cast(Any, applicability.family), cast(dict[str, Any], raw_decision)
        )
        answer = {output_port: canonical}
        if applicability.family == "work_result":
            answer.update(
                {port: value for port, value in typed_outputs.items() if port != output_port}
            )
        if applicability.family == "implementation_plan":
            self.runtime.semantic_output_records(context, {"outputs": answer})
        elif applicability.family == "work_result":
            semantic_records = self.runtime.semantic_output_records(context, {"outputs": answer})
        answer_hash = canonical_decision_answer_hash(answer)

        existing_ack = await self.runtime.read_submission_acknowledgement(context)
        if existing_ack is not None:
            existing_payload = await self.runtime.resolve_staged_callback_payload(
                context.run_id,
                context.execution_id,
                worktree_lock_held=True,
            )
            existing = DecisionSubmissionEnvelope.model_validate(existing_payload)
            if existing.answer_sha256 != answer_hash:
                raise ValueError("a different decision answer is already durably staged")
            if on_existing_receipt is not None:
                on_existing_receipt()
            return existing_ack
        if (
            current_attempt is not None
            and len(current_attempt.decision_answer_rejections) >= DECISION_ANSWER_REJECTION_BUDGET
        ):
            raise DecisionAnswerBudgetExhaustedError(
                execution_id=context.execution_id,
                budget=DECISION_ANSWER_REJECTION_BUDGET,
                observed=len(current_attempt.decision_answer_rejections),
            )

        # The model answered the request rendered from the dispatch snapshot.
        # Keep that exact request and its read boundary frozen through staging;
        # the authoritative boundary command below compares it with the current
        # projection and rejects changed inputs/authority while permitting an
        # unrelated tail.
        projection = context.graph_projection
        observed_position = context.graph_position
        resolved = resolve_decision_context(projection, context.node_id)
        schema_id, schema_version, schema_sha256, _schema = decision_answer_schema_for_node(
            projection, context.node_id
        )
        decision_request_id = (
            "decision-request-"
            + hashlib.sha256(
                f"{context.dispatch_event_id}\x00{context.execution_id}".encode("utf-8")
            ).hexdigest()[:24]
        )
        if applicability.family == "implementation_plan":
            compile_implementation_plan(
                projection,
                node_id=context.node_id,
                execution_id=context.execution_id,
                answer=canonical,
            )
        else:
            compilation = compile_decision(
                projection,
                node_id=context.node_id,
                decision_request_id=decision_request_id,
                base_graph_position=observed_position,
                answer=canonical,
            )
            if applicability.family not in {"verification_decision", "work_result"}:
                dry_run = apply_command(
                    projection,
                    [],
                    "submit_patch",
                    {
                        "patch_id": compilation.patch_id,
                        "base_graph_position": compilation.base_graph_position,
                        "ops": list(compilation.ops),
                    },
                    PatchCommandContext(
                        run_id=context.run_id,
                        current_graph_position=observed_position,
                        actor=Actor(
                            kind=ActorKind.CONTROLLER,
                            id="decision-compiler",
                            role="decision-compiler",
                        ),
                        proposed_by_node_id=context.node_id,
                        actor_role="planner",
                    ),
                    FakeClock(),
                    SequentialIdGenerator(),
                )
                if not dry_run or dry_run[0].event_type != "graph_patch_accepted":
                    reason = dry_run[0].payload.get("reason") if dry_run else "empty patch plan"
                    raise ValueError(f"decision consequence validation failed: {reason}")

        context_payload = resolved.protected_question_context()
        context_bytes = canonical_callback_payload_bytes(context_payload)
        context_hash, _ = callback_payload_identity(context_payload)
        boundary = await self.runtime.run_worktree_boundary(
            capture_file_state_boundary,
            worktree_path=context.worktree_path,
            run_id=context.run_id,
            node_id=context.node_id,
            execution_id=context.execution_id,
            base_snapshot_id=context.base_snapshot_id,
            policy=self.runtime.authority_file_state_policy(context),
            baseline=self.runtime.file_state_baselines.get(context.execution_id),
            lock_held=True,
        )
        if boundary.rejection_record is not None:
            raise CompromisedFileStateError("decision answer changed protected workspace state")
        staged = await self.runtime.run_worktree_boundary(
            self.runtime.capture_runner_boundary,
            context.worktree_path,
            self.runtime.authority_file_state_policy(context),
            self.runtime.authority_cache_policy(context),
            "submission",
            snapshot_id=self.runtime.managed_snapshot_id("staged", context.execution_id),
            force_include_paths=list(boundary.force_include_paths),
            observed_status=boundary.observed_status,
            baseline=self.runtime.file_state_baselines.get(context.execution_id),
            lock_held=True,
        )

        controller_output_records: list[dict[str, Any]] | None = None
        validation_witness: dict[str, Any] | None = None
        if applicability.family == "work_result":
            compilation = compile_decision(
                projection,
                node_id=context.node_id,
                decision_request_id=decision_request_id,
                base_graph_position=observed_position,
                answer=canonical,
            )
            controller_output_records = [
                record.model_dump(mode="json", by_alias=True)
                for record in compilation.output_records
            ]
            controller_output_records.extend(semantic_records)
            if canonical.get("status") == "ready":
                candidate_records = self.runtime.output_records_for_submit(context, [])
                for record in candidate_records:
                    if record.get("record_type") == "candidate":
                        value = record.get("value")
                        if isinstance(value, dict):
                            value["summary"] = canonical["summary"]
                controller_output_records.extend(candidate_records)
                submission_gate_report: SubmissionGateReport | None = None
                submission_gate_baseline: SubmissionGateBaseline | None = None
                if self.runtime.requires_submission_quality_gate(context):
                    submission_gate_baseline = await self.runtime.load_submission_gate_baseline(
                        context
                    )
                    try:
                        submission_gate_report = await enforce_submission_quality_gate(
                            run_id=context.run_id,
                            node_id=context.node_id,
                            execution_id=context.execution_id,
                            lease_id=context.lease_id,
                            lease_generation=context.lease_generation,
                            base_snapshot_id=context.base_snapshot_id,
                            base_tree_sha=submission_gate_baseline.base_tree_sha,
                            node_payload=context.node_payload,
                            dynamic_feature=routine_snapshot_dynamic_feature_view(
                                context.graph_projection
                            ),
                            worktree_path=context.worktree_path,
                            baseline=submission_gate_baseline,
                            candidate_tree_sha=staged.snapshot.tree_sha,
                            snapshot_commit_sha=staged.snapshot.commit_sha,
                            resolved_commands=submission_gate_commands_from_baseline(
                                submission_gate_baseline
                            ),
                            ownership=self.runtime.submission_gate_ownership(
                                context,
                                base_tree_sha=submission_gate_baseline.base_tree_sha,
                                candidate_tree_sha=staged.snapshot.tree_sha,
                            ),
                        )
                    except SubmissionQualityGateError as exc:
                        durable_audit_reference = (
                            await self.runtime.persist_submission_gate_failure(
                                context,
                                baseline=submission_gate_baseline,
                                candidate_tree_sha=staged.snapshot.tree_sha,
                                error=exc,
                            )
                        )
                        setattr(exc, "durable_audit_reference", durable_audit_reference)
                        setattr(exc, "candidate_tree_sha", staged.snapshot.tree_sha)
                        raise
                    audit_reference = await self.runtime.persist_submission_gate_audit(
                        context,
                        phase="submission",
                        base_tree_sha=submission_gate_baseline.base_tree_sha,
                        candidate_tree_sha=staged.snapshot.tree_sha,
                        status=submission_gate_report.status,
                        failure_fingerprint=None,
                        report=submission_gate_report.model_dump(mode="json"),
                    )
                    validation_witness = bind_submission_gate_witness(
                        submission_gate_report,
                        snapshot_id=staged.snapshot.id,
                        snapshot_ref=staged.snapshot.ref,
                        commit_sha=staged.snapshot.commit_sha,
                        tree_sha=staged.snapshot.tree_sha,
                        boundary_hash=staged.boundary_hash,
                        durable_audit_reference=audit_reference,
                        baseline=submission_gate_baseline,
                    ).model_dump(mode="json")
                controller_output_records.append(
                    await self.runtime.run_worktree_boundary(
                        file_state_output_record,
                        boundary,
                        staged.snapshot,
                        node_id=context.node_id,
                        execution_id=context.execution_id,
                        base_snapshot_id=context.base_snapshot_id,
                        worktree_path=context.worktree_path,
                        inspection_boundary_entries=staged.entries,
                        hidden=staged.hidden,
                        lock_held=True,
                    )
                )

        async def publish_decision_artifacts_and_stage() -> GraphCommandResult:
            async with self.runtime.artifact_store.publication():
                context_ref = await self.runtime.artifact_store.put(
                    context_bytes, media_type="application/json", encoding="utf-8"
                )
                if context_ref.content_hash != context_hash:
                    raise ValueError("question context store returned a noncanonical hash")
                request = DecisionSubmissionRequest(
                    decision_request_id=decision_request_id,
                    execution_id=context.execution_id,
                    routine_snapshot_record_id=resolved.routine_snapshot_record_id,
                    interaction_contract="decision-v1",
                    answer_schema_id=schema_id,
                    answer_schema_version=schema_version,
                    answer_schema_sha256=schema_sha256,
                    compiler_contract_version=DECISION_COMPILER_CONTRACT_VERSION,
                    question_context_ref=context_ref,
                    question_context_sha256=context_hash,
                    bound_inputs=resolved.bound_inputs,
                )
                envelope = DecisionSubmissionEnvelope.model_validate(
                    {
                        "format": "decision-submission-v1",
                        "request": request,
                        "answer_attempt_id": submission.answer_attempt_id,
                        "answer": answer,
                        "answer_sha256": answer_hash,
                        "runtime_file_state": next(
                            (
                                FileStateRecord.model_validate(record)
                                for record in controller_output_records or ()
                                if record.get("record_type") == "file_state"
                            ),
                            None,
                        ),
                    }
                )
                receipt = await capture_decision_answer_receipt(
                    artifact_store=self.runtime.artifact_store,
                    session_factory=self.runtime.session_factory,
                    run_id=context.run_id,
                    worktree_path=resolve_orchestrator_source_root(),
                    status="accepted",
                    answer_family=cast(Any, applicability.family),
                    request=submission.arguments,
                    response={"disposition": "durably_staged"},
                    answer=answer,
                    question_context=context_payload,
                    request_model=request,
                    answer_attempt_id=submission.answer_attempt_id,
                    delivery_id=delivery_id,
                    graph_position=observed_position,
                    node_id=context.node_id,
                    publication_held=True,
                )
                payload = envelope.model_dump(mode="json", by_alias=True)
                payload_bytes = canonical_callback_payload_bytes(payload)
                payload_hash, payload_size = callback_payload_identity(payload)
                payload_ref = await self.runtime.artifact_store.put(
                    payload_bytes, media_type="application/json", encoding="utf-8"
                )
                if payload_ref.size_bytes != payload_size:
                    raise ValueError("artifact store returned a noncanonical decision size")
                return await self.runtime.handle_command_retry_stale(
                    context.run_id,
                    await self.runtime.current_position(context.run_id),
                    "stage_runner_submission",
                    {
                        "node_id": context.node_id,
                        "execution_id": context.execution_id,
                        "lease_id": context.lease_id,
                        "lease_generation": context.lease_generation,
                        "base_snapshot_id": context.base_snapshot_id,
                        "observed_graph_position": observed_position,
                        "idempotency_key": f"{decision_request_id}:submit",
                        "payload_hash": payload_hash,
                        "payload": payload,
                        "payload_ref": payload_ref.model_dump(mode="json"),
                        "decision_answer_receipt_ref": receipt.artifact_ref.model_dump(mode="json"),
                        "staged_snapshot_id": staged.snapshot.id,
                        "staged_snapshot_ref": staged.snapshot.ref,
                        "staged_commit_sha": staged.snapshot.commit_sha,
                        "staged_tree_sha": staged.snapshot.tree_sha,
                        "boundary_hash": staged.boundary_hash,
                        "boundary_entries": staged.entries,
                        "cache_authority_hash": context.cache_authority_hash,
                        "cache_roots": staged.cache_roots,
                        "cache_status_evidence": staged.cache_status_evidence,
                        "controller_output_records": controller_output_records,
                        "validation_witness": validation_witness,
                        "complete_node": True,
                        "new_state": (
                            "failed" if canonical.get("status") == "blocked" else "completed"
                        ),
                    },
                    preserve_observed_graph_position=True,
                )

        result = await self.runtime.run_worktree_boundary(
            publish_decision_artifacts_and_stage, lock_held=True, offload=False
        )
        reason = self.runtime.callback_conflict_reason(result.events)
        if reason is not None:
            if self.runtime.callback_has_stale_rejection(result.events):
                raise DecisionBindingConflictError(f"submit callback rejected: {reason}")
            raise ValueError(f"submit callback rejected: {reason}")
        if not any(event.event_type == "runner_submission_staged" for event in result.events):
            receipt = await self.runtime.read_submission_acknowledgement(context)
            if receipt is None:
                raise ValueError("stage command returned no event or durable receipt")
            if on_existing_receipt is not None:
                on_existing_receipt()
            return receipt
        await self.runtime.run_worktree_boundary(
            self.runtime.publish_snapshot, context.worktree_path, staged.snapshot, lock_held=True
        )
        await self.runtime.crash_barrier.wait_if_armed(
            run_id=context.run_id,
            execution_id=context.execution_id,
            point="after_staging_pre_witness",
            observation=self.runtime.crash_barrier_observation(
                context,
                point="after_staging_pre_witness",
                attempt_state="submission_staged",
            ),
        )
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="decision answer is durably staged pending trusted terminal closure",
            execution_id=context.execution_id,
            graph_position=result.projection_position,
        )
