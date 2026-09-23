"""Runner-recovery restoration owned by the graph outbox dispatcher."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol, cast

from orchestrator.git import (
    GitError,
    SelectiveRestoreResult,
    WorktreeError,
    ensure_snapshot_ref,
    restore_baseline_worktree,
    restore_paths,
)
from orchestrator.graph import (
    GraphProjection,
    RunnerRecoveryRequestedPayload,
    execution_attempts_view,
    recovery_proof_hash,
)
from orchestrator.graph_runtime.controller import GraphCommandResult
from orchestrator.graph_runtime.errors import (
    RecoveryCompletionRejectedError,
    RecoveryEventError,
    RecoveryRestoreError,
)
from orchestrator.graph_runtime.outbox import OutboxItem


class RunnerRecoveryRestorer(Protocol):
    """Restores one durable recovery request into its shared worktree."""

    def __call__(
        self,
        worktree_path: str | Path,
        snapshot_id: str,
        paths: list[str],
        *,
        expected_tree_sha: str | None = None,
    ) -> SelectiveRestoreResult: ...


class RunnerRecoveryEffect:
    """Restore and durably acknowledge one runner-recovery outbox intent.

    The dispatcher retains at-least-once delivery and acknowledgement. This
    effect owns the physical restoration and graph acknowledgement, using the
    dispatcher's existing lock, worktree boundary, and stale-command retry.
    """

    def __init__(
        self,
        *,
        worktree_path: str | Path,
        worktree_execution_lock: asyncio.Lock,
        read_projection: Callable[[str], Awaitable[GraphProjection]],
        run_worktree_boundary: Callable[..., Awaitable[Any]],
        current_position: Callable[[str], Awaitable[int]],
        handle_command_retry_stale: Callable[
            [str, int, str, dict[str, object]], Awaitable[GraphCommandResult]
        ],
        quiesce_previous_writer: Callable[[str, str], Awaitable[None]],
        restorer: RunnerRecoveryRestorer = restore_paths,
    ) -> None:
        self._worktree_path = str(worktree_path)
        self._worktree_execution_lock = worktree_execution_lock
        self._read_projection = read_projection
        self._run_worktree_boundary = run_worktree_boundary
        self._current_position = current_position
        self._handle_command_retry_stale = handle_command_retry_stale
        self._quiesce_previous_writer = quiesce_previous_writer
        self._restorer = restorer

    async def dispatch(self, item: OutboxItem, *, worktree_lock_held: bool = False) -> None:
        """Restore the requested durable baseline paths and record proof."""
        if not worktree_lock_held:
            async with self._worktree_execution_lock:
                await self.dispatch(item, worktree_lock_held=True)
            return
        recovery_id = item.payload.get("recovery_id")
        if not isinstance(recovery_id, str):
            raise RecoveryEventError("runner_recovery missing recovery_id")
        projection = await self._read_projection(item.run_id)
        attempt_identities = execution_attempts_view(projection)
        request_execution_id = item.payload.get("execution_id")
        if not isinstance(request_execution_id, str):
            raise RecoveryEventError(f"runner recovery {recovery_id} has invalid execution_id")
        attempt = attempt_identities.get(request_execution_id)
        if attempt is None or attempt.recovery_id != recovery_id:
            raise RecoveryEventError(f"unknown runner_recovery_requested: {recovery_id}")
        if attempt.state in {"recovered", "finalized"}:
            return
        if attempt.state != "recovery_requested":
            raise RecoveryEventError(f"runner recovery {recovery_id} is not pending")
        await self._quiesce_previous_writer(item.run_id, request_execution_id)
        try:
            payload_fields = RunnerRecoveryRequestedPayload.model_fields
            payload = RunnerRecoveryRequestedPayload.model_validate(
                {field: item.payload[field] for field in payload_fields if field in item.payload}
            ).model_dump(mode="json")
        except ValueError as exc:
            raise RecoveryEventError(
                f"runner recovery {recovery_id} has malformed requested event"
            ) from exc
        required_strings = (
            "execution_id",
            "node_id",
            "lease_id",
            "baseline_snapshot_id",
            "baseline_tree_sha",
        )
        values = {key: payload.get(key) for key in required_strings}
        if not all(isinstance(value, str) for value in values.values()):
            raise RecoveryEventError(f"runner recovery {recovery_id} has invalid identity")
        lease_generation = payload.get("lease_generation")
        paths = payload.get("paths")
        if not isinstance(lease_generation, int) or isinstance(lease_generation, bool):
            raise RecoveryEventError(f"runner recovery {recovery_id} has invalid lease generation")
        if not isinstance(paths, list):
            raise RecoveryEventError(f"runner recovery {recovery_id} has invalid paths")
        recovery_paths: list[str] = []
        for candidate_path in cast(list[object], paths):
            if not isinstance(candidate_path, str):
                raise RecoveryEventError(f"runner recovery {recovery_id} has invalid paths")
            recovery_paths.append(candidate_path)
        recovery_scope = payload.get("recovery_scope", "selective")
        if recovery_scope not in {"selective", "full_baseline"}:
            raise RecoveryEventError(f"runner recovery {recovery_id} has invalid scope")
        try:
            baseline_ref = attempt.baseline_snapshot_ref
            baseline_commit = attempt.baseline_commit_sha
            if not isinstance(baseline_ref, str) or not isinstance(baseline_commit, str):
                raise RecoveryEventError(f"runner recovery {recovery_id} has no owned baseline ref")
            await self._run_worktree_boundary(
                ensure_snapshot_ref,
                self._worktree_path,
                str(values["baseline_snapshot_id"]),
                expected_ref=baseline_ref,
                expected_commit_sha=baseline_commit,
                expected_tree_sha=str(values["baseline_tree_sha"]),
                lock_held=True,
            )
            if recovery_scope == "full_baseline":
                restoration = await self._run_worktree_boundary(
                    restore_baseline_worktree,
                    self._worktree_path,
                    str(values["baseline_snapshot_id"]),
                    expected_tree_sha=str(values["baseline_tree_sha"]),
                    lock_held=True,
                )
            elif recovery_paths:
                restoration = await self._run_worktree_boundary(
                    self._restorer,
                    self._worktree_path,
                    str(values["baseline_snapshot_id"]),
                    recovery_paths,
                    expected_tree_sha=str(values["baseline_tree_sha"]),
                    lock_held=True,
                )
            else:
                restoration = SelectiveRestoreResult((), (), ())
        except (GitError, WorktreeError) as exc:
            raise RecoveryRestoreError(f"runner recovery {recovery_id} restore failed") from exc
        proof = recovery_proof_hash(
            execution_id=str(values["execution_id"]),
            recovery_id=recovery_id,
            node_id=str(values["node_id"]),
            lease_id=str(values["lease_id"]),
            lease_generation=lease_generation,
            baseline_snapshot_id=str(values["baseline_snapshot_id"]),
            baseline_tree_sha=str(values["baseline_tree_sha"]),
            requested_paths=restoration.requested_paths,
            restored_paths=restoration.restored_paths,
            removed_paths=restoration.removed_paths,
            recovery_scope=str(recovery_scope),
        )
        result = await self._handle_command_retry_stale(
            item.run_id,
            await self._current_position(item.run_id),
            "complete_runner_recovery",
            {
                "execution_id": values["execution_id"],
                "recovery_id": recovery_id,
                "node_id": values["node_id"],
                "lease_id": values["lease_id"],
                "lease_generation": lease_generation,
                "baseline_snapshot_id": values["baseline_snapshot_id"],
                "baseline_tree_sha": values["baseline_tree_sha"],
                "requested_paths": list(restoration.requested_paths),
                "proof_hash": proof,
                "restored_paths": list(restoration.restored_paths),
                "removed_paths": list(restoration.removed_paths),
                "recovery_scope": recovery_scope,
            },
        )
        rejected = next(
            (
                event
                for event in result.events
                if event.event_type == "command_rejected"
                and event.payload.get("command_type") == "complete_runner_recovery"
            ),
            None,
        )
        if rejected is not None:
            reason = rejected.payload.get("reason") or "complete_runner_recovery rejected"
            raise RecoveryCompletionRejectedError(str(reason))
