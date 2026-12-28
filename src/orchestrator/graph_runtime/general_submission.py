"""General and advisory runner-submission orchestration.

This module owns the non-decision submission protocol.  Completion witnessing
and finalization intentionally remain with dispatch.
"""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, NoReturn, Protocol, cast

from orchestrator.artifacts import ArtifactStore
from orchestrator.config import FailureDiagnostic
from orchestrator.graph import (
    BoundaryValidationError,
    EventEnvelope,
    GraphProjection,
    is_decision_family_name,
    MAX_CALLBACK_BYTES,
    boundary_manifest_hash,
    callback_payload_identity,
    canonical_callback_payload_bytes,
    execution_attempts_view,
    non_gap_planner_completion_contract_satisfied,
    routine_snapshot_dynamic_feature_view,
)
from orchestrator.graph_runtime.decision_submission import (
    DECISION_ANSWER_REJECTION_BUDGET,
    DecisionSubmissionOrchestrator,
    decision_answer_rejection_is_countable,
    submission_delivery_id,
)
from orchestrator.graph_runtime.errors import (
    CompromisedFileStateError,
    DecisionAnswerBudgetExhaustedError,
    DecisionAnswerDeliveryConflictError,
    SubmissionCallbackConflictError,
    SubmissionExecutionIdentityError,
    SubmissionQualityGateError,
    classify_failure,
    validate_submission_execution_identity,
)
from orchestrator.graph_runtime.file_state import (
    capture_file_state_boundary,
    file_state_output_record,
    file_state_rejection_record,
)
from orchestrator.graph_runtime.gate_ownership import GateOwnership
from orchestrator.graph_runtime.submission_gate import (
    SubmissionGateBaseline,
    SubmissionGateCommandResult,
    bind_submission_gate_witness,
    enforce_submission_quality_gate,
    gate_rejection_evidence,
    submission_gate_commands_from_baseline,
)
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionContract,
    SubmissionInvocation,
    SubmissionRejectedError,
    SubmissionRejectionCategory,
    SubmissionRejectionEvidence,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
)


class GeneralSubmissionContext(Protocol):
    @property
    def run_id(self) -> str: ...
    @property
    def node_id(self) -> str: ...
    @property
    def node_kind(self) -> str: ...
    @property
    def node_role(self) -> str: ...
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


class SubmissionState(Protocol):
    grades: list[tuple[str, str, str | None]]
    submitted_callback: bool
    submission_acknowledgement: SubmissionAcknowledgement | None
    first_submission_rejection_category: SubmissionRejectionCategory | None
    first_submission_rejection_detail: str | None
    submission_rejection_categories: set[SubmissionRejectionCategory]
    latest_submission_rejection: SubmissionAcknowledgement | None
    decision_answer_budget_exhausted: bool
    graph_patch_submitted: bool
    graph_patch_accepted: bool
    graph_successor_accepted: bool
    graph_finalization_accepted: bool
    close_delivery: RunnerExecutionCloseDelivery | None

    async def stop_runner_after_noncorrectable_rejection(
        self, acknowledgement: SubmissionAcknowledgement
    ) -> RunnerExecutionCloseDelivery | None: ...


class GeneralSubmissionRuntime(Protocol):
    @property
    def worktree_execution_lock(self) -> Any: ...
    @property
    def file_state_baselines(self) -> Mapping[str, Any]: ...
    @property
    def artifact_store(self) -> ArtifactStore: ...

    async def read_submission_acknowledgement(
        self, context: GeneralSubmissionContext
    ) -> SubmissionAcknowledgement | None: ...
    async def resolve_staged_callback_payload(
        self, run_id: str, execution_id: str, *, worktree_lock_held: bool
    ) -> dict[str, Any]: ...
    async def current_position(self, run_id: str) -> int: ...
    async def read_projection(self, run_id: str) -> GraphProjection: ...
    def utcnow(self) -> datetime: ...
    async def staged_close_request(
        self, context: GeneralSubmissionContext
    ) -> RunnerExecutionCloseRequest: ...
    async def record_close_delivery(
        self,
        context: GeneralSubmissionContext,
        close_request_id: str,
        state: str,
        *,
        transport_session_id: str | None = None,
        reason: str | None = None,
    ) -> RunnerExecutionCloseDelivery | None: ...
    async def run_worktree_boundary(
        self, operation: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any: ...
    async def handle_command_retry_stale(
        self, run_id: str, observed_position: int, command_name: str, payload: dict[str, Any]
    ) -> Any: ...
    async def load_submission_gate_baseline(
        self, context: GeneralSubmissionContext
    ) -> SubmissionGateBaseline: ...
    def submission_gate_ownership(
        self, context: GeneralSubmissionContext, *, base_tree_sha: str, candidate_tree_sha: str
    ) -> GateOwnership: ...
    async def persist_submission_gate_failure(
        self,
        context: GeneralSubmissionContext,
        *,
        baseline: SubmissionGateBaseline,
        candidate_tree_sha: str,
        error: SubmissionQualityGateError,
    ) -> str | None: ...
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
    ) -> str: ...
    async def wait_after_staging(self, context: GeneralSubmissionContext) -> None: ...
    def submission_contract(
        self, context: GeneralSubmissionContext
    ) -> SubmissionContract | None: ...
    def semantic_output_records(
        self, context: GeneralSubmissionContext, args: dict[str, Any]
    ) -> list[dict[str, object]]: ...
    def output_records_for_submit(
        self, context: GeneralSubmissionContext, grades: list[Any]
    ) -> list[dict[str, object]]: ...
    def declared_output_contract_error(
        self, context: GeneralSubmissionContext, records: list[dict[str, object]]
    ) -> str | None: ...
    async def controller_ready_semantic_records(
        self, records: list[dict[str, object]], projection: GraphProjection, store: ArtifactStore
    ) -> list[dict[str, object]]: ...
    def authority_file_state_policy(self, context: GeneralSubmissionContext) -> Any: ...
    def authority_cache_policy(self, context: GeneralSubmissionContext) -> Any: ...
    def capture_runner_boundary(self, *args: Any, **kwargs: Any) -> Any: ...
    def managed_snapshot_id(self, kind: str, execution_id: str) -> str: ...
    def callback_conflict_reason(self, events: Any) -> str | None: ...
    def requires_submission_quality_gate(self, context: GeneralSubmissionContext) -> bool: ...
    def requires_graph_patch_before_submit(self, context: GeneralSubmissionContext) -> bool: ...
    async def submit_override(
        self,
        context: GeneralSubmissionContext,
        grades: list[Any],
        output_records: list[dict[str, object]] | None,
    ) -> tuple[bool, SubmissionAcknowledgement | None]: ...


def _is_decision(context: GeneralSubmissionContext) -> bool:
    from orchestrator.graph import resolve_decision_applicability

    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    return applicability is not None and is_decision_family_name(applicability.family)


class GeneralSubmissionOrchestrator:
    """Stages general and advisory payloads with their distinct decoding policy."""

    def __init__(self, runtime: GeneralSubmissionRuntime) -> None:
        self.runtime = runtime

    async def submit(
        self,
        context: GeneralSubmissionContext,
        grades: list[Any],
        output_records: list[dict[str, object]] | None = None,
        *,
        worktree_lock_held: bool | None = None,
        on_existing_receipt: Callable[[], None] | None = None,
        quality_gate: bool = True,
    ) -> SubmissionAcknowledgement:
        """Stage one submission.

        `quality_gate=False` stages without running the worker's acceptance
        commands. It is used only for an incomplete task-unit candidate, which
        is staged to keep unfinished work and is never evaluated.
        """
        if worktree_lock_held is None:
            worktree_lock_held = context.execution_id in self.runtime.file_state_baselines
        if not worktree_lock_held:
            async with self.runtime.worktree_execution_lock:
                return await self.submit(
                    context,
                    grades,
                    output_records,
                    worktree_lock_held=True,
                    on_existing_receipt=on_existing_receipt,
                    quality_gate=quality_gate,
                )
        submitted = (
            list(output_records)
            if output_records is not None
            else self.runtime.output_records_for_submit(context, grades)
        )
        contract_error = self.runtime.declared_output_contract_error(context, submitted)
        if contract_error is not None:
            raise ValueError(contract_error)
        overridden, override = await self.runtime.submit_override(context, grades, output_records)
        if overridden:
            return override or _staged_ack(context)
        observed_position = await self.runtime.current_position(context.run_id)
        submitted = await self.runtime.run_worktree_boundary(
            self.runtime.controller_ready_semantic_records,
            submitted,
            context.graph_projection,
            self.runtime.artifact_store,
            lock_held=True,
            offload=False,
        )
        existing = await self.runtime.read_submission_acknowledgement(context)
        if existing is not None:
            staged_payload = await self.runtime.resolve_staged_callback_payload(
                context.run_id,
                context.execution_id,
                worktree_lock_held=True,
            )
            frozen_records = staged_payload.get("output_records")
            if not isinstance(frozen_records, list):
                raise ValueError("staged submission has no canonical output records")
            frozen_record_items = cast(list[object], frozen_records)
            if any(not isinstance(record, dict) for record in frozen_record_items):
                raise ValueError("staged submission has no canonical output records")
            typed_frozen_records = [cast(dict[str, Any], record) for record in frozen_record_items]
            frozen_authored = [
                record
                for record in typed_frozen_records
                if record.get("record_kind") != "file_state"
            ]
            if canonical_callback_payload_bytes(
                {"output_records": frozen_authored}
            ) != canonical_callback_payload_bytes({"output_records": submitted}):
                raise ValueError("a different submission is already durably staged")
            if on_existing_receipt is not None:
                on_existing_receipt()
            return existing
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
            await self._reject_file_state(context, observed_position, boundary.rejection_record)
        payload: dict[str, object] = {"output_records": submitted}
        try:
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
        except CompromisedFileStateError as exc:
            if exc.classification is None:
                raise
            # Only the prepared tree shows what the agent committed or hid from status.
            await self._reject_file_state(
                context,
                observed_position,
                file_state_rejection_record(
                    exc.classification,
                    run_id=context.run_id,
                    node_id=context.node_id,
                    execution_id=context.execution_id,
                    base_snapshot_id=context.base_snapshot_id,
                ),
            )
        validation_witness: dict[str, Any] | None = None
        if quality_gate and self.runtime.requires_submission_quality_gate(context):
            baseline = await self.runtime.load_submission_gate_baseline(context)
            try:
                report = await enforce_submission_quality_gate(
                    run_id=context.run_id,
                    node_id=context.node_id,
                    execution_id=context.execution_id,
                    lease_id=context.lease_id,
                    lease_generation=context.lease_generation,
                    base_snapshot_id=context.base_snapshot_id,
                    base_tree_sha=baseline.base_tree_sha,
                    node_payload=context.node_payload,
                    dynamic_feature=routine_snapshot_dynamic_feature_view(context.graph_projection),
                    worktree_path=context.worktree_path,
                    baseline=baseline,
                    candidate_tree_sha=staged.snapshot.tree_sha,
                    snapshot_commit_sha=staged.snapshot.commit_sha,
                    resolved_commands=submission_gate_commands_from_baseline(baseline),
                    ownership=self.runtime.submission_gate_ownership(
                        context,
                        base_tree_sha=baseline.base_tree_sha,
                        candidate_tree_sha=staged.snapshot.tree_sha,
                    ),
                )
            except SubmissionQualityGateError as exc:
                setattr(
                    exc,
                    "durable_audit_reference",
                    await self.runtime.persist_submission_gate_failure(
                        context,
                        baseline=baseline,
                        candidate_tree_sha=staged.snapshot.tree_sha,
                        error=exc,
                    ),
                )
                raise
            audit_reference = await self.runtime.persist_submission_gate_audit(
                context,
                phase="submission",
                base_tree_sha=baseline.base_tree_sha,
                candidate_tree_sha=staged.snapshot.tree_sha,
                status=report.status,
                failure_fingerprint=None,
                report=report.model_dump(mode="json"),
            )
            validation_witness = bind_submission_gate_witness(
                report,
                snapshot_id=staged.snapshot.id,
                snapshot_ref=staged.snapshot.ref,
                commit_sha=staged.snapshot.commit_sha,
                tree_sha=staged.snapshot.tree_sha,
                boundary_hash=staged.boundary_hash,
                durable_audit_reference=audit_reference,
                baseline=baseline,
            ).model_dump(mode="json")
        submitted.append(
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
        payload_bytes = canonical_callback_payload_bytes(payload)
        payload_hash, payload_size = callback_payload_identity(payload)

        async def publish_and_stage() -> Any:
            async with self.runtime.artifact_store.publication():
                ref = await self.runtime.artifact_store.put(
                    payload_bytes, media_type="application/json", encoding="utf-8"
                )
                data: dict[str, object] = {
                    "node_id": context.node_id,
                    "execution_id": context.execution_id,
                    "lease_id": context.lease_id,
                    "lease_generation": context.lease_generation,
                    "base_snapshot_id": context.base_snapshot_id,
                    "observed_graph_position": observed_position,
                    "idempotency_key": f"{context.dispatch_event_id}:{context.execution_id}:submit",
                    "payload_hash": payload_hash,
                    "payload": payload,
                    "payload_ref": ref.model_dump(mode="json"),
                    "staged_snapshot_id": staged.snapshot.id,
                    "staged_snapshot_ref": staged.snapshot.ref,
                    "staged_commit_sha": staged.snapshot.commit_sha,
                    "staged_tree_sha": staged.snapshot.tree_sha,
                    "boundary_hash": staged.boundary_hash,
                    "boundary_entries": staged.entries,
                    "cache_authority_hash": context.cache_authority_hash,
                    "cache_roots": staged.cache_roots,
                    "cache_status_evidence": staged.cache_status_evidence,
                }
                if validation_witness is not None:
                    data["validation_witness"] = validation_witness
                if ref.size_bytes != payload_size:
                    raise ValueError("artifact store returned a noncanonical callback size")
                return await self.runtime.handle_command_retry_stale(
                    context.run_id, observed_position, "stage_runner_submission", data
                )

        result = await self.runtime.run_worktree_boundary(
            publish_and_stage, lock_held=True, offload=False
        )
        reason = self.runtime.callback_conflict_reason(result.events)
        if reason is not None:
            if _is_callback_conflict(result.events):
                raise SubmissionCallbackConflictError(f"submit callback rejected: {reason}")
            raise ValueError(f"submit callback rejected: {reason}")
        if not any(event.event_type == "runner_submission_staged" for event in result.events):
            receipt = await self.runtime.read_submission_acknowledgement(context)
            if receipt is None:
                raise ValueError("stage command returned no event or durable receipt")
            if on_existing_receipt is not None:
                on_existing_receipt()
            return receipt
        from orchestrator.git import publish_snapshot

        await self.runtime.run_worktree_boundary(
            publish_snapshot, context.worktree_path, staged.snapshot, lock_held=True
        )
        await self.runtime.wait_after_staging(context)
        return SubmissionAcknowledgement(
            disposition="durably_staged",
            message="submission is durably staged and pending successful runner return; it is not yet accepted or completed",
            execution_id=context.execution_id,
            graph_position=result.projection_position,
        )

    async def _reject_file_state(
        self,
        context: GeneralSubmissionContext,
        observed_position: int,
        rejection_record: dict[str, object],
    ) -> NoReturn:
        """Record which paths were rejected, then refuse the submission."""
        payload: dict[str, object] = {
            "output_records": [],
            "file_state_rejected": rejection_record,
        }
        result = await self.runtime.handle_command_retry_stale(
            context.run_id,
            observed_position,
            "stage_runner_submission",
            {
                "node_id": context.node_id,
                "execution_id": context.execution_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "base_snapshot_id": context.base_snapshot_id,
                "observed_graph_position": observed_position,
                "idempotency_key": f"{context.dispatch_event_id}:{context.execution_id}:file-state-rejected",
                "payload_hash": _payload_hash(payload),
                "payload": payload,
                "staged_snapshot_id": context.base_snapshot_id,
                "staged_snapshot_ref": f"refs/orchestrator/snapshots/{context.base_snapshot_id}",
                "staged_commit_sha": "0" * 40,
                "staged_tree_sha": "0" * 40,
                "boundary_hash": boundary_manifest_hash(
                    "0" * 40, [], [], context.cache_authority_hash
                ),
                "boundary_entries": [],
                "cache_authority_hash": context.cache_authority_hash,
                "cache_roots": [],
                "cache_status_evidence": [],
                "complete_node": False,
            },
        )
        if any(event.event_type == "file_state_rejected" for event in result.events):
            raise CompromisedFileStateError(
                "runner file-state boundary rejected; recovery awaits runner exit"
            )
        raise ValueError("submit callback rejected: file-state boundary rejected")


def _is_callback_conflict(events: Sequence[EventEnvelope]) -> bool:
    for event in events:
        if event.event_type in {"callback_rejected_conflict", "callback_rejected_stale"}:
            return True
        if event.event_type == "callback_duplicate_returned":
            prior = event.payload.get("prior_result")
            if isinstance(prior, dict) and cast(dict[str, Any], prior).get("outcome") in {
                "callback_rejected_conflict",
                "callback_rejected_stale",
            }:
                return True
    return False


class ExecutionSubmissionCoordinator[Context: GeneralSubmissionContext]:
    """Owns runner-facing submission callback policy for both submission families."""

    def __init__(
        self,
        runtime: GeneralSubmissionRuntime,
        decision: DecisionSubmissionOrchestrator[Context],
        general: GeneralSubmissionOrchestrator,
    ) -> None:
        self.runtime, self.decision, self.general = runtime, decision, general

    async def submit(
        self,
        context: Context,
        state: SubmissionState,
        runner: Any,
        submission: dict[str, Any] | SubmissionInvocation | None,
        *,
        managed: bool,
    ) -> SubmissionAcknowledgement:
        # Direct, non-managed callers have no durable attempt to reconcile.
        # Their legacy callback contract returns the session receipt on repeat.
        if not managed and state.submission_acknowledgement is not None:
            return state.submission_acknowledgement
        decision_submission = _is_decision(context)
        if managed and not decision_submission and isinstance(submission, SubmissionInvocation):
            # A delayed answer belongs to the original execution. Reject it
            # before consulting or charging the replacement's repair allowance.
            try:
                validate_submission_execution_identity(
                    submission.execution_id, context.execution_id
                )
            except SubmissionExecutionIdentityError as error:
                raise SubmissionRejectedError(_rejected_ack(context, error)) from error
        receipt_was_existing = False

        def note_existing_receipt() -> None:
            nonlocal receipt_was_existing
            receipt_was_existing = True

        try:
            existing_ack = (
                await self.runtime.read_submission_acknowledgement(context) if managed else None
            )
            receipt_was_existing = existing_ack is not None
            if (
                managed
                and existing_ack is None
                and not decision_submission
                and isinstance(submission, SubmissionInvocation)
            ):
                await self._check_general_rejection_budget(context, submission, state)
            raw_envelope = (
                submission.arguments if isinstance(submission, SubmissionInvocation) else submission
            )
            if raw_envelope is not None:
                envelope_size = len(canonical_callback_payload_bytes(raw_envelope))
                if envelope_size > MAX_CALLBACK_BYTES:
                    raise BoundaryValidationError(
                        f"submit envelope exceeds the {MAX_CALLBACK_BYTES}-byte callback limit"
                    )
            if existing_ack is None:
                await self._require_planner_patch(context, state, decision_submission, managed)
            if decision_submission:
                acknowledgement = await self.decision.submit(
                    context, submission, on_existing_receipt=note_existing_receipt
                )
            else:
                authored = (
                    submission.arguments
                    if isinstance(submission, SubmissionInvocation)
                    else submission
                )
                contract = self.runtime.submission_contract(context)
                records = (
                    self.runtime.semantic_output_records(
                        context, authored if authored is not None else {"outputs": {}}
                    )
                    if contract is not None
                    and contract.requires_arguments
                    and submission is not None
                    else None
                )
                acknowledgement = await self.general.submit(
                    context, state.grades, records, on_existing_receipt=note_existing_receipt
                )
        except SubmissionRejectedError as exc:
            await self._reject(state, exc.acknowledgement)
            raise
        except (DecisionAnswerBudgetExhaustedError, DecisionAnswerDeliveryConflictError) as exc:
            acknowledgement = _rejected_ack(context, exc)
            if isinstance(exc, DecisionAnswerBudgetExhaustedError):
                state.decision_answer_budget_exhausted = True
            await self._reject(state, acknowledgement)
            raise SubmissionRejectedError(acknowledgement) from None
        except ValueError as exc:
            acknowledgement = await self._value_error_ack(
                context, state, submission, decision_submission, exc
            )
            await self._reject(state, acknowledgement)
            raise SubmissionRejectedError(acknowledgement) from None
        state.submitted_callback = True
        state.submission_acknowledgement = acknowledgement or _staged_ack(context)
        if (
            managed
            and not receipt_was_existing
            and state.submission_acknowledgement.disposition == "durably_staged"
        ):
            request = await self.runtime.staged_close_request(context)
            close_method = getattr(runner, "request_execution_close", None)
            capability = getattr(runner, "execution_close_capability", None)
            if (
                not callable(close_method)
                or not isinstance(capability, RunnerExecutionCloseCapability)
                or not capability.supported
            ):
                raise ValueError("selected runner does not support staged execution closure")
            existing_delivery = await self.runtime.record_close_delivery(
                context, request.close_request_id, "delivery_started"
            )
            if existing_delivery is not None:
                delivery = existing_delivery
            else:
                try:
                    result = close_method(request)
                    if not inspect.isawaitable(result):
                        raise ValueError("runner execution-close adapter is not awaitable")
                    delivery = await cast(Awaitable[RunnerExecutionCloseDelivery], result)
                except Exception as exc:
                    await self.runtime.record_close_delivery(
                        context, request.close_request_id, "delivery_failed", reason=str(exc)
                    )
                    raise
            if (
                delivery.execution_id != context.execution_id
                or delivery.close_request_id != request.close_request_id
            ):
                raise ValueError("runner close delivery did not match the durable obligation")
            if existing_delivery is None:
                await self.runtime.record_close_delivery(
                    context,
                    request.close_request_id,
                    delivery.disposition,
                    transport_session_id=delivery.transport_session_id,
                )
            state.close_delivery = delivery
        elif not managed and decision_submission:
            # Legacy workflows retain their existing runner behavior. They do not
            # have a graph attempt from which a durable close request can be read.
            complete = getattr(runner, "request_terminal_answer_completion", None)
            if callable(complete):
                result = complete()
                if not inspect.isawaitable(result):
                    raise ValueError("runner terminal completion hook is not awaitable")
                await result
        return state.submission_acknowledgement

    async def _require_planner_patch(
        self,
        context: Context,
        state: SubmissionState,
        decision: bool,
        managed: bool,
    ) -> None:
        if decision or not self.runtime.requires_graph_patch_before_submit(context):
            return
        if not state.graph_patch_submitted:
            raise ValueError(
                "planner nodes must call submit_graph_patch before submit; submit an accepted graph patch first"
            )
        if not state.graph_patch_accepted:
            raise ValueError(
                "planner nodes must have an accepted submit_graph_patch before submit; use patch rejection feedback to submit a corrected patch"
            )
        remaining = context.node_payload.get("reliable_plan_remaining_horizons")
        if (
            not isinstance(context.node_payload.get("reliable_plan_skeleton_id"), str)
            or context.node_kind != "planner"
            or context.node_role == "gap_planner"
        ):
            return
        satisfied = (
            non_gap_planner_completion_contract_satisfied(
                await self.runtime.read_projection(context.run_id), context.node_id
            )
            if managed
            else state.graph_patch_accepted
            and (
                context.node_payload.get("semantic_stage") != "successor_planning"
                or (
                    state.graph_successor_accepted
                    if isinstance(remaining, int) and remaining > 1
                    else state.graph_finalization_accepted
                )
            )
        )
        if satisfied:
            return
        if (
            context.node_payload.get("semantic_stage") == "successor_planning"
            and isinstance(remaining, int)
            and remaining > 1
        ):
            raise ValueError(
                "nonfinal reliable-plan horizon must create an accepted successor planner, pass-gated by this batch verifier, before submit"
            )
        if context.node_payload.get("semantic_stage") == "successor_planning":
            raise ValueError(
                "final reliable-plan horizon must atomically create the batch, dynamic acceptance check, final audit, and final gate before submit"
            )
        raise ValueError(
            "initial reliable-plan planner must atomically create discovery, plan verification, and the first successor planner before submit"
        )

    async def _reject(
        self, state: SubmissionState, acknowledgement: SubmissionAcknowledgement
    ) -> None:
        category = acknowledgement.rejection_category or "submission_format_rejected"
        if state.first_submission_rejection_category is None:
            state.first_submission_rejection_category = category
            state.first_submission_rejection_detail = acknowledgement.message
        state.submission_rejection_categories.add(category)
        state.latest_submission_rejection = acknowledgement
        if (
            acknowledgement.failure_diagnostic is not None
            and acknowledgement.failure_diagnostic.category == "budget_exhaustion"
        ):
            state.decision_answer_budget_exhausted = True
        await state.stop_runner_after_noncorrectable_rejection(acknowledgement)

    async def _check_general_rejection_budget(
        self,
        context: Context,
        submission: SubmissionInvocation,
        state: SubmissionState,
    ) -> None:
        """Apply receipt-first retry and rejection-budget rules to typed workers."""
        projection = await self.runtime.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        if attempt is None:
            return
        delivery_id = submission_delivery_id(submission)
        payload_hash = hashlib.sha256(
            canonical_callback_payload_bytes(submission.arguments)
        ).hexdigest()
        existing = next(
            (
                item
                for item in attempt.decision_answer_rejections
                if item.delivery_id == delivery_id
            ),
            None,
        )
        if existing is not None:
            if existing.answer_sha256 != payload_hash:
                raise DecisionAnswerDeliveryConflictError(
                    "a trusted submission delivery identity carried different content"
                )
            rejection_evidence = existing.rejection_evidence
            raise SubmissionRejectedError(
                SubmissionAcknowledgement(
                    disposition="rejected",
                    message=(
                        rejection_evidence.final_diagnostic
                        if rejection_evidence is not None
                        else existing.failure_diagnostic.message
                    ),
                    execution_id=context.execution_id,
                    rejection_category=(
                        rejection_evidence.category if rejection_evidence is not None else None
                    ),
                    rejection_evidence=rejection_evidence,
                    failure_diagnostic=existing.failure_diagnostic,
                )
            )
        if len(attempt.decision_answer_rejections) >= DECISION_ANSWER_REJECTION_BUDGET:
            state.decision_answer_budget_exhausted = True
            raise DecisionAnswerBudgetExhaustedError(
                execution_id=context.execution_id,
                budget=DECISION_ANSWER_REJECTION_BUDGET,
                observed=len(attempt.decision_answer_rejections),
            )

    async def _value_error_ack(
        self,
        context: Context,
        state: SubmissionState,
        submission: dict[str, Any] | SubmissionInvocation | None,
        decision: bool,
        exc: ValueError,
    ) -> SubmissionAcknowledgement:
        detail = str(exc).removeprefix("submit callback rejected:").strip()
        category: SubmissionRejectionCategory = "submission_format_rejected"
        evidence = SubmissionRejectionEvidence(
            category=category,
            final_diagnostic=detail[-2_048:] or "submission rejected",
            evidence_truncated=len(detail) > 2_048,
        )
        if isinstance(exc, SubmissionQualityGateError) and isinstance(
            exc.report, SubmissionGateCommandResult
        ):
            gate = gate_rejection_evidence(exc.report)
            category = (
                "validation_environment_blocked"
                if gate.category == "validation_environment_blockage"
                else "candidate_check_failed"
            )
            evidence = SubmissionRejectionEvidence(
                category=category,
                command=gate.command,
                command_source=gate.command_source,
                command_sha256=gate.command_sha256,
                exit_code=gate.exit_code,
                timed_out=gate.timed_out,
                failed_test_ids=gate.failed_test_ids,
                failed_test_ids_truncated=gate.failed_test_ids_truncated,
                final_diagnostic=gate.final_diagnostic or detail[-2_048:],
                stdout_sha256=gate.stdout_sha256,
                stderr_sha256=gate.stderr_sha256,
                stdout_bytes=gate.stdout_bytes,
                stderr_bytes=gate.stderr_bytes,
                stdout_truncated=gate.stdout_truncated,
                stderr_truncated=gate.stderr_truncated,
                evidence_truncated=gate.evidence_truncated,
                failure_identity_status=gate.failure_identity_status,
                semantic_failure_fingerprint=gate.semantic_failure_fingerprint,
                durable_audit_reference=getattr(exc, "durable_audit_reference", None),
            )
        transport_envelope_error = isinstance(exc, BoundaryValidationError)
        if transport_envelope_error:
            # This rejection occurred at the bounded ingress validator, before
            # semantic decoding. Do not re-canonicalize or persist the rejected
            # envelope as an answer receipt, and do not consume answer repair.
            diagnostic = FailureDiagnostic(
                category="infrastructure_environment",
                code="submission.transport_envelope_rejected",
                message=(f"submission envelope rejected at transport boundary: {detail}"[-2_048:]),
                next_action="resolve_environment",
                correction_allowed=False,
            )
            evidence = SubmissionRejectionEvidence(
                category="submission_format_rejected",
                final_diagnostic=diagnostic.message,
                evidence_truncated=len(detail) > 1_900,
            )
        else:
            diagnostic = classify_failure(
                exc,
                protected_evidence_refs=(
                    (evidence.durable_audit_reference,) if evidence.durable_audit_reference else ()
                ),
            )
        if isinstance(submission, SubmissionInvocation) and decision_answer_rejection_is_countable(
            exc
        ):
            if transport_envelope_error:
                return SubmissionAcknowledgement(
                    disposition="rejected",
                    message=(f"{category}: {evidence.final_diagnostic}")[-4_096:],
                    execution_id=context.execution_id,
                    rejection_category=category,
                    rejection_evidence=evidence,
                    failure_diagnostic=diagnostic,
                )
            if decision:
                try:
                    diagnostic = await self.decision.prepare_rejection(
                        context,
                        submission,
                        exc,
                        detail=detail,
                        rejection_category=category,
                        rejection_evidence=evidence,
                    )
                except DecisionAnswerBudgetExhaustedError as exhausted:
                    diagnostic = classify_failure(exhausted)
                    state.decision_answer_budget_exhausted = True
            else:
                # Reuse the existing per-attempt durable rejection allowance.
                # Its event/projection names retain decision-v1 terminology
                # for replay compatibility, while this path accounts for all
                # typed managed graph submissions.
                current_projection = await self.runtime.read_projection(context.run_id)
                current_attempt = execution_attempts_view(current_projection).get(
                    context.execution_id
                )
                if (
                    current_attempt is not None
                    and len(current_attempt.decision_answer_rejections) + 1
                    >= DECISION_ANSWER_REJECTION_BUDGET
                ):
                    diagnostic = classify_failure(
                        DecisionAnswerBudgetExhaustedError(
                            execution_id=context.execution_id,
                            budget=DECISION_ANSWER_REJECTION_BUDGET,
                            observed=len(current_attempt.decision_answer_rejections) + 1,
                        )
                    )
                try:
                    await self.decision.record_rejection(
                        context,
                        submission,
                        hashlib.sha256(
                            canonical_callback_payload_bytes(submission.arguments)
                        ).hexdigest(),
                        diagnostic,
                        rejection_evidence=evidence,
                    )
                except DecisionAnswerBudgetExhaustedError as exhausted:
                    diagnostic = classify_failure(exhausted)
                    state.decision_answer_budget_exhausted = True
            if diagnostic.category == "budget_exhaustion":
                state.decision_answer_budget_exhausted = True
        return SubmissionAcknowledgement(
            disposition="rejected",
            message=(f"{category}: {evidence.final_diagnostic}")[-4_096:],
            execution_id=context.execution_id,
            rejection_category=category,
            rejection_evidence=evidence,
            failure_diagnostic=diagnostic,
        )


def _staged_ack(context: GeneralSubmissionContext) -> SubmissionAcknowledgement:
    return SubmissionAcknowledgement(
        disposition="durably_staged",
        message="submission is durably staged and pending successful runner return; it is not yet accepted or completed",
        execution_id=context.execution_id,
    )


def _rejected_ack(
    context: GeneralSubmissionContext,
    error: DecisionAnswerBudgetExhaustedError
    | DecisionAnswerDeliveryConflictError
    | SubmissionExecutionIdentityError,
) -> SubmissionAcknowledgement:
    detail = str(error)
    return SubmissionAcknowledgement(
        disposition="rejected",
        message=detail,
        execution_id=context.execution_id,
        rejection_category="submission_format_rejected",
        rejection_evidence=SubmissionRejectionEvidence(
            category="submission_format_rejected", final_diagnostic=detail
        ),
        failure_diagnostic=classify_failure(error),
    )


def _payload_hash(payload: dict[str, object]) -> str:
    return callback_payload_identity(payload)[0]
