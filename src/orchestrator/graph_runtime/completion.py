"""Completion and recovery ownership for managed graph executions.

This module owns runner-return witnessing, finalization, staged-payload
integrity, and recovery requests. Dispatch retains runner/process lifetime and
supplies only narrow lower-level effects.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Literal, Protocol, cast

from sqlalchemy.exc import OperationalError

from orchestrator.artifacts import ArtifactIntegrityError
from orchestrator.db import is_retriable_sqlite_write_conflict
from orchestrator.git import PreparedSnapshot, SnapshotPathLimitError
from orchestrator.graph import (
    BoundaryValidationError,
    BuilderCheckpointReason,
    DecisionSubmissionEnvelope,
    EventEnvelope,
    FileStatePolicy,
    FileStateRecord,
    GraphProjection,
    RunnerBoundaryEntry,
    StoredArtifactRef,
    WorktreeStatus,
    boundary_manifest_hash,
    callback_payload_identity,
    canonical_callback_payload_bytes,
    candidate_inspection_from_file_state,
    validate_candidate_inspection_scope,
    decode_submission_payload,
    effective_node_max_attempts,
    execution_attempts_view,
    resolve_decision_applicability,
    thaw_json,
)
from orchestrator.graph_runtime.controller import GraphCommandResult
from orchestrator.graph_runtime.errors import (
    CacheScanBudgetExceededError,
    CompromisedFileStateError,
    DecisionBindingConflictError,
    GraphEventEnvelopeTooLargeError,
    RecoveryEventError,
)
from orchestrator.graph_runtime.file_state import FileStateBoundaryResult, WorktreeFileStateBaseline

logger = logging.getLogger(__name__)


CompletionReason = Literal[
    "runner_died",
    "cancelled",
    "staged_artifact_missing",
    "staged_artifact_corrupt",
    "submission_repair_exhausted",
    "invalid_planner_proposal",
    "submission_format_rejected",
    "candidate_check_failed",
    "validation_environment_blocked",
]
RunnerReturnKind = Literal["successful_return", "terminal_answer_completed"]


class CompletionContext(Protocol):
    @property
    def run_id(self) -> str: ...
    @property
    def node_id(self) -> str: ...
    @property
    def node_kind(self) -> str: ...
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
    def cache_authority_hash(self) -> str: ...
    @property
    def graph_projection(self) -> GraphProjection: ...
    @property
    def graph_position(self) -> int: ...


class CompletionBoundaryCapture(Protocol):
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


class CompletionServices(Protocol):
    """Typed lower-level effects required by the completion owner."""

    @property
    def worktree_execution_lock(self) -> asyncio.Lock: ...

    async def read_projection(self, run_id: str) -> GraphProjection: ...
    async def current_position(self, run_id: str) -> int: ...
    async def ensure_previous_writer_gone(self, run_id: str, execution_id: str) -> None: ...

    async def handle_command_retry_stale(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object],
    ) -> GraphCommandResult: ...

    def file_state_baseline(self, execution_id: str) -> WorktreeFileStateBaseline | None: ...
    def authority_file_state_policy(self, context: CompletionContext) -> FileStatePolicy: ...

    async def capture_file_state(
        self,
        context: CompletionContext,
        *,
        policy: FileStatePolicy,
        baseline: WorktreeFileStateBaseline | None,
    ) -> FileStateBoundaryResult: ...

    async def capture_runner_boundary(
        self,
        context: CompletionContext,
        *,
        label: Literal["final", "recovery", "checkpoint"],
        force_include_paths: list[str] | None = None,
        observed_status: WorktreeStatus | None = None,
    ) -> CompletionBoundaryCapture: ...

    async def publish_snapshot(self, worktree_path: str, snapshot: PreparedSnapshot) -> None: ...

    async def verify_snapshot(
        self,
        worktree_path: str,
        snapshot_id: str,
        *,
        expected_ref: str,
        expected_commit_sha: str,
        expected_tree_sha: str,
    ) -> None: ...

    async def read_artifact(self, ref: StoredArtifactRef, *, worktree_lock_held: bool) -> bytes: ...

    def callback_conflict_reason(self, events: list[EventEnvelope]) -> str | None: ...
    def callback_has_stale_rejection(self, events: list[EventEnvelope]) -> bool: ...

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
    ) -> list[dict[str, Any]]: ...

    async def record_gatekeeper_verdicts(
        self,
        context: CompletionContext,
        projection_position: int,
        accepted_events: list[EventEnvelope],
    ) -> None: ...


def _validated_runtime_file_state(
    record: FileStateRecord | None,
    *,
    execution_id: str,
    node_id: str,
    base_snapshot_id: str,
    snapshot_id: str,
    snapshot_ref: str | None,
    commit_sha: str | None,
    tree_sha: str,
    boundary_entries: tuple[RunnerBoundaryEntry, ...] = (),
) -> FileStateRecord | None:
    """Reuse only the exact server-owned capture sealed at submission staging."""
    if record is None:
        # Historical envelopes did not carry the capture. Their existing
        # minimal carrier remains readable, with inspection unavailable.
        return None
    record = FileStateRecord.model_validate(record.model_dump(mode="json", by_alias=True))
    if (
        record.record_id != f"file-state-{execution_id}"
        or record.record_kind != "file_state"
        or record.record_type != "file_state"
        or record.schema_ != "FileStateRecord"
        or record.port != "file_state"
        or record.producer_node_id != node_id
        or record.base_snapshot_id != base_snapshot_id
        or record.snapshot_id != snapshot_id
        or record.verdict != "captured"
        or record.graph_position is not None
        or record.position is not None
        or record.acceptance_identity is not None
        or record.git is None
        or record.git.commit_sha != commit_sha
        or record.git.tree_sha != tree_sha
        or record.git.ref != snapshot_ref
        or record.git.no_commit_reason is not None
    ):
        raise ValueError("staged runtime file-state does not match witnessed execution authority")
    inspection = candidate_inspection_from_file_state(record)
    if inspection is None:
        raise ValueError("staged runtime file-state has no immutable candidate inspection")
    validate_candidate_inspection_scope(inspection, boundary_entries)
    return record


class GraphCompletionCoordinator:
    """Own runner completion, finalization, payload integrity, and recovery."""

    def __init__(self, services: CompletionServices) -> None:
        self._services = services

    async def witness_runner_completion(
        self,
        context: CompletionContext,
        *,
        runner_return_kind: RunnerReturnKind = "successful_return",
        close_request_id: str | None = None,
        worktree_lock_held: bool = False,
    ) -> bool:
        if not worktree_lock_held:
            async with self._services.worktree_execution_lock:
                return await self.witness_runner_completion(
                    context,
                    runner_return_kind=runner_return_kind,
                    close_request_id=close_request_id,
                    worktree_lock_held=True,
                )
        projection = await self._services.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        if attempt is None or attempt.state != "submission_staged":
            raise ValueError("runner execution has no staged callback to witness")
        await self._services.ensure_previous_writer_gone(context.run_id, context.execution_id)
        policy = self._services.authority_file_state_policy(context)
        file_state = await self._services.capture_file_state(
            context,
            policy=policy,
            baseline=self._services.file_state_baseline(context.execution_id),
        )
        capture = await self._services.capture_runner_boundary(
            context,
            label="final",
            force_include_paths=list(file_state.force_include_paths),
            observed_status=file_state.observed_status,
        )
        result = await self._command(
            context.run_id,
            "witness_runner_completion",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "staged_payload_hash": attempt.payload_hash,
                "staged_payload_size_bytes": attempt.payload_size_bytes,
                "staged_snapshot_id": attempt.staged_snapshot_id,
                "staged_snapshot_ref": attempt.staged_snapshot_ref,
                "staged_commit_sha": attempt.staged_commit_sha,
                "staged_tree_sha": attempt.staged_tree_sha,
                "staged_boundary_hash": attempt.staged_boundary_hash,
                "runner_return_kind": runner_return_kind,
                "close_request_id": close_request_id,
                "final_snapshot_id": capture.snapshot.id,
                "final_snapshot_ref": capture.snapshot.ref,
                "final_commit_sha": capture.snapshot.commit_sha,
                "final_tree_sha": capture.snapshot.tree_sha,
                "boundary_hash": capture.boundary_hash,
                "boundary_entries": capture.entries,
                "cache_authority_hash": context.cache_authority_hash,
                "cache_roots": capture.cache_roots,
                "cache_status_evidence": capture.cache_status_evidence,
            },
        )
        reason = self._services.callback_conflict_reason(result.events)
        if reason is not None:
            if self._services.callback_has_stale_rejection(result.events):
                raise DecisionBindingConflictError(f"runner completion witness rejected: {reason}")
            raise ValueError(f"runner completion witness rejected: {reason}")
        await self._services.publish_snapshot(context.worktree_path, capture.snapshot)
        return any(
            event.event_type == "runner_completion_witnessed" for event in result.events
        ) and not any(
            event.event_type in {"runner_boundary_mismatch", "runner_recovery_requested"}
            for event in result.events
        )

    async def finalize_runner_execution(
        self,
        context: CompletionContext,
        *,
        worktree_lock_held: bool = False,
    ) -> None:
        if not worktree_lock_held:
            async with self._services.worktree_execution_lock:
                await self.finalize_runner_execution(context, worktree_lock_held=True)
            return
        callback_payload = await self.resolve_staged_payload(
            context.run_id, context.execution_id, worktree_lock_held=True
        )
        projection = await self._services.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        if attempt is None or attempt.state != "completion_witnessed":
            raise ValueError("runner completion and final boundary are not durably witnessed")
        applicability = resolve_decision_applicability(projection, context.node_id)
        decoded_submission = decode_submission_payload(
            callback_payload,
            interaction_contract="decision-v1" if applicability is not None else "legacy",
        )
        decision_question_context = await self._resolve_decision_question_context(
            decoded_submission, worktree_lock_held=True
        )
        exact_identity = (
            attempt.final_snapshot_id,
            attempt.final_snapshot_ref,
            attempt.final_commit_sha,
            attempt.final_tree_sha,
            attempt.final_boundary_hash,
        )
        if not all(isinstance(value, str) and value for value in exact_identity):
            raise ValueError("durable completion witness has incomplete snapshot identity")
        controller_output_records: list[dict[str, Any]] | None = None
        if (
            isinstance(decoded_submission, DecisionSubmissionEnvelope)
            and applicability is not None
            and applicability.family == "work_result"
        ):
            thawed_answer = thaw_json(decoded_submission.answer)
            if not isinstance(thawed_answer, dict) or "decision" not in thawed_answer:
                raise ValueError("staged worker result answer is malformed")
            controller_output_records = self._services.work_result_controller_records(
                context,
                answer=thawed_answer,
                decision_request_id=decoded_submission.request.decision_request_id,
                snapshot_id=cast(str, attempt.staged_snapshot_id),
                snapshot_ref=attempt.staged_snapshot_ref,
                commit_sha=attempt.staged_commit_sha,
                tree_sha=cast(str, attempt.staged_tree_sha),
                boundary_entries=attempt.staged_boundary_entries,
                runtime_file_state=_validated_runtime_file_state(
                    decoded_submission.runtime_file_state,
                    execution_id=context.execution_id,
                    node_id=context.node_id,
                    base_snapshot_id=context.base_snapshot_id,
                    snapshot_id=cast(str, attempt.staged_snapshot_id),
                    snapshot_ref=attempt.staged_snapshot_ref,
                    commit_sha=attempt.staged_commit_sha,
                    tree_sha=cast(str, attempt.staged_tree_sha),
                    boundary_entries=attempt.staged_boundary_entries,
                ),
            )
        await self._services.verify_snapshot(
            context.worktree_path,
            cast(str, attempt.staged_snapshot_id),
            expected_ref=cast(str, attempt.staged_snapshot_ref),
            expected_commit_sha=cast(str, attempt.staged_commit_sha),
            expected_tree_sha=cast(str, attempt.staged_tree_sha),
        )
        await self._services.verify_snapshot(
            context.worktree_path,
            cast(str, attempt.final_snapshot_id),
            expected_ref=cast(str, attempt.final_snapshot_ref),
            expected_commit_sha=cast(str, attempt.final_commit_sha),
            expected_tree_sha=cast(str, attempt.final_tree_sha),
        )
        result = await self._command(
            context.run_id,
            "finalize_runner_execution",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "final_snapshot_id": attempt.final_snapshot_id,
                "final_snapshot_ref": attempt.final_snapshot_ref,
                "final_commit_sha": attempt.final_commit_sha,
                "final_tree_sha": attempt.final_tree_sha,
                "boundary_hash": attempt.final_boundary_hash,
                "boundary_entries": [
                    entry.model_dump(mode="json") for entry in attempt.final_boundary_entries
                ],
                "cache_authority_hash": context.cache_authority_hash,
                "cache_roots": [
                    root.model_dump(mode="json")
                    for root in attempt.final_cache_roots
                    if not isinstance(root, str)
                ],
                "cache_status_evidence": [
                    item.model_dump(mode="json") for item in attempt.final_cache_status_evidence
                ],
                "callback_payload": callback_payload,
                "decision_base_graph_position": (
                    attempt.observed_graph_position
                    if isinstance(decoded_submission, DecisionSubmissionEnvelope)
                    else None
                ),
                "decision_question_context": decision_question_context,
                "controller_output_records": controller_output_records,
            },
        )
        reason = self._services.callback_conflict_reason(result.events)
        if reason is not None:
            if self._services.callback_has_stale_rejection(result.events):
                raise DecisionBindingConflictError(f"runner finalization rejected: {reason}")
            raise ValueError(f"runner finalization rejected: {reason}")
        await self._services.record_gatekeeper_verdicts(
            context, result.projection_position, result.events
        )

    async def resolve_staged_payload(
        self,
        run_id: str,
        execution_id: str,
        *,
        worktree_lock_held: bool = False,
    ) -> dict[str, Any]:
        projection = await self._services.read_projection(run_id)
        attempt = execution_attempts_view(projection).get(execution_id)
        if attempt is None or attempt.state not in {"submission_staged", "completion_witnessed"}:
            raise ValueError("runner execution has no staged callback")
        if attempt.payload_ref is None:
            legacy = thaw_json(attempt.payload)
            if not isinstance(legacy, dict):
                raise ValueError("legacy staged callback payload is unavailable")
            return cast(dict[str, Any], legacy)
        ref = StoredArtifactRef.model_validate(attempt.payload_ref.model_dump(mode="json"))
        content = await self._services.read_artifact(ref, worktree_lock_held=worktree_lock_held)
        try:
            decoded = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArtifactIntegrityError("staged callback artifact is not canonical JSON") from exc
        if not isinstance(decoded, dict):
            raise ArtifactIntegrityError("staged callback artifact must contain an object")
        payload = cast(dict[str, Any], decoded)
        payload_hash, payload_size = callback_payload_identity(payload)
        if payload_hash != attempt.payload_hash or payload_size != attempt.payload_size_bytes:
            raise ArtifactIntegrityError("staged callback artifact does not match durable identity")
        return payload

    async def checkpoint_task_builder(
        self,
        context: CompletionContext,
        reason: BuilderCheckpointReason,
        report: str,
        *,
        worktree_lock_held: bool = False,
    ) -> None:
        """Retain a quiesced builder's files before releasing its execution lease."""
        if not worktree_lock_held:
            async with self._services.worktree_execution_lock:
                await self.checkpoint_task_builder(context, reason, report, worktree_lock_held=True)
            return
        await self._services.ensure_previous_writer_gone(context.run_id, context.execution_id)
        capture = await self._services.capture_runner_boundary(context, label="checkpoint")
        snapshot = capture.snapshot
        await self._services.publish_snapshot(context.worktree_path, snapshot)
        result = await self._command(
            context.run_id,
            "checkpoint_task_builder",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "final_snapshot_id": snapshot.id,
                "final_snapshot_ref": snapshot.ref,
                "final_commit_sha": snapshot.commit_sha,
                "final_tree_sha": snapshot.tree_sha,
                "boundary_hash": capture.boundary_hash,
                "boundary_entries": capture.entries,
                "cache_authority_hash": context.cache_authority_hash,
                "cache_roots": capture.cache_roots,
                "cache_status_evidence": capture.cache_status_evidence,
                "reason": reason,
                "report": report[-2_000:],
            },
        )
        if conflict := self._services.callback_conflict_reason(result.events):
            raise ValueError(f"builder checkpoint rejected: {conflict}")

    async def request_runner_recovery(
        self,
        context: CompletionContext,
        reason: CompletionReason,
        *,
        publish_snapshot_ref: bool = True,
        error_detail: str | None = None,
        first_error_detail: str | None = None,
        retry_after_recovery: bool = False,
        worktree_lock_held: bool = False,
    ) -> None:
        if not worktree_lock_held:
            async with self._services.worktree_execution_lock:
                await self.request_runner_recovery(
                    context,
                    reason,
                    publish_snapshot_ref=publish_snapshot_ref,
                    error_detail=error_detail,
                    first_error_detail=first_error_detail,
                    retry_after_recovery=retry_after_recovery,
                    worktree_lock_held=True,
                )
            return
        # Releasing the worktree after an exhausted write retry leaves an
        # unwitnessed execution's files available to a new writer.  Keep this
        # exact owner through transient SQLite contention until the recovery
        # request can become durable; a permanently locked database leaves the
        # run owned instead of falsely reporting it as quiescent.
        retry_delay = 0.1
        while True:
            try:
                await self._request_runner_recovery_once(
                    context,
                    reason,
                    publish_snapshot_ref=publish_snapshot_ref,
                    error_detail=error_detail,
                    first_error_detail=first_error_detail,
                    retry_after_recovery=retry_after_recovery,
                )
                return
            except OperationalError as exc:
                if not is_retriable_sqlite_write_conflict(exc):
                    raise
                logger.warning(
                    "SQLite contention delayed recovery of execution %s; retaining worktree owner",
                    context.execution_id,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 1.0)

    async def _request_runner_recovery_once(
        self,
        context: CompletionContext,
        reason: CompletionReason,
        *,
        publish_snapshot_ref: bool,
        error_detail: str | None,
        first_error_detail: str | None,
        retry_after_recovery: bool,
    ) -> None:
        await self._services.ensure_previous_writer_gone(context.run_id, context.execution_id)
        try:
            capture = await self._services.capture_runner_boundary(context, label="recovery")
            result = await self._command(
                context.run_id,
                "request_runner_recovery",
                {
                    "execution_id": context.execution_id,
                    "node_id": context.node_id,
                    "lease_id": context.lease_id,
                    "lease_generation": context.lease_generation,
                    "reason": reason,
                    "error_detail": error_detail,
                    "first_error_detail": first_error_detail,
                    "recovery_snapshot_id": capture.snapshot.id,
                    "recovery_snapshot_ref": capture.snapshot.ref,
                    "recovery_commit_sha": capture.snapshot.commit_sha,
                    "max_attempts": self._runtime_death_max_attempts(context) or 0,
                    "retry_after_recovery": retry_after_recovery,
                    "final_tree_sha": capture.snapshot.tree_sha,
                    "boundary_hash": capture.boundary_hash,
                    "boundary_entries": capture.entries,
                    "cache_authority_hash": context.cache_authority_hash,
                    "observed_cache_roots": capture.cache_roots,
                    "cache_status_evidence": capture.cache_status_evidence,
                },
            )
        except (
            BoundaryValidationError,
            CacheScanBudgetExceededError,
            CompromisedFileStateError,
            GraphEventEnvelopeTooLargeError,
            SnapshotPathLimitError,
        ):
            # Also when an agent changed more files than one event can list. The
            # whole baseline is then restored, which needs no list.
            await self._request_budget_exhaustion_recovery(
                context,
                reason,
                error_detail=error_detail,
                first_error_detail=first_error_detail,
                retry_after_recovery=retry_after_recovery,
            )
            return
        if self._services.callback_conflict_reason(result.events) is None and publish_snapshot_ref:
            await self._services.publish_snapshot(context.worktree_path, capture.snapshot)

    async def _request_budget_exhaustion_recovery(
        self,
        context: CompletionContext,
        reason: CompletionReason,
        *,
        error_detail: str | None,
        first_error_detail: str | None,
        retry_after_recovery: bool,
    ) -> None:
        projection = await self._services.read_projection(context.run_id)
        attempt = execution_attempts_view(projection).get(context.execution_id)
        if (
            attempt is None
            or attempt.baseline_tree_sha is None
            or attempt.baseline_boundary_hash is None
        ):
            raise RecoveryEventError("cache budget recovery has no durable baseline")
        await self._command(
            context.run_id,
            "request_runner_recovery",
            {
                "execution_id": context.execution_id,
                "node_id": context.node_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "reason": reason,
                "error_detail": error_detail,
                "first_error_detail": first_error_detail,
                "max_attempts": self._runtime_death_max_attempts(context) or 0,
                "retry_after_recovery": retry_after_recovery,
                "final_tree_sha": attempt.baseline_tree_sha,
                "boundary_hash": boundary_manifest_hash(
                    attempt.baseline_tree_sha, [], [], context.cache_authority_hash
                ),
                "boundary_entries": [],
                "cache_authority_hash": context.cache_authority_hash,
                "observed_cache_roots": [],
                "cache_status_evidence": [],
                "recovery_scope": "full_baseline",
            },
        )

    async def _resolve_decision_question_context(
        self, decoded_submission: object, *, worktree_lock_held: bool
    ) -> dict[str, Any] | None:
        if not isinstance(decoded_submission, DecisionSubmissionEnvelope):
            return None
        question_ref = decoded_submission.request.question_context_ref
        content = await self._services.read_artifact(
            question_ref, worktree_lock_held=worktree_lock_held
        )
        try:
            raw_question = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArtifactIntegrityError(
                "protected decision question context is not canonical JSON"
            ) from exc
        if not isinstance(raw_question, dict):
            raise ArtifactIntegrityError(
                "protected decision question context must contain an object"
            )
        decision_question_context = cast(dict[str, Any], raw_question)
        context_hash, context_size = callback_payload_identity(decision_question_context)
        if (
            canonical_callback_payload_bytes(decision_question_context) != content
            or context_hash != decoded_submission.request.question_context_sha256
            or context_hash != question_ref.content_hash
            or context_hash != question_ref.artifact_id
            or context_size != question_ref.size_bytes
        ):
            raise ArtifactIntegrityError(
                "protected decision question context does not match durable identity"
            )
        return decision_question_context

    async def _command(
        self, run_id: str, command_type: str, payload: dict[str, object]
    ) -> GraphCommandResult:
        return await self._services.handle_command_retry_stale(
            run_id,
            await self._services.current_position(run_id),
            command_type,
            payload,
        )

    @staticmethod
    def _runtime_death_max_attempts(context: CompletionContext) -> int | None:
        return effective_node_max_attempts(
            context.node_kind, context.node_payload.get("max_attempts")
        )
