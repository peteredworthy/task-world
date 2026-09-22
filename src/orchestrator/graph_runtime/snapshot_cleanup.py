"""Snapshot-cleanup side effects owned by the graph outbox dispatcher."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from orchestrator.git import delete_snapshot_ref
from orchestrator.graph import (
    CleanupRequestedPayload,
    EventEnvelope,
    GraphProjection,
    cleanup_applied_ids_view,
    cleanup_requested_events_view,
    file_state_records_view,
)
from orchestrator.graph_runtime.controller import GraphCommandResult
from orchestrator.graph_runtime.file_state import apply_cleanup_requested
from orchestrator.graph_runtime.outbox import OutboxItem


class SnapshotCleanupEffect:
    """Apply and durably acknowledge one snapshot-cleanup outbox intent.

    The dispatcher owns at-least-once outbox delivery and acknowledgement. This
    effect owns the cleanup side effect and its graph acknowledgement while
    using the dispatcher's existing lock, worktree boundary, and stale-command
    retry collaborators. A crash between those two actions redelivers the same
    durable intent without creating another ownership or transaction boundary.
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
    ) -> None:
        self._worktree_path = str(worktree_path)
        self._worktree_execution_lock = worktree_execution_lock
        self._read_projection = read_projection
        self._run_worktree_boundary = run_worktree_boundary
        self._current_position = current_position
        self._handle_command_retry_stale = handle_command_retry_stale

    async def dispatch(self, item: OutboxItem, *, worktree_lock_held: bool = False) -> None:
        """Apply a cleanup side effect and record its durable result."""
        if not worktree_lock_held:
            async with self._worktree_execution_lock:
                await self.dispatch(item, worktree_lock_held=True)
            return

        try:
            durable_cleanup = CleanupRequestedPayload.model_validate(
                {
                    field_name: item.payload.get(field_name)
                    for field_name in CleanupRequestedPayload.model_fields
                    if field_name in item.payload
                }
            )
        except ValueError as exc:
            raise ValueError(f"malformed snapshot cleanup outbox intent: {exc}") from exc
        durable_payload = durable_cleanup.model_dump(mode="json")
        cleanup_id = durable_cleanup.cleanup_id
        projection = await self._read_projection(item.run_id)
        if cleanup_applied_ids_view(projection).get(cleanup_id) is True:
            return
        cleanup_request = cleanup_requested_events_view(projection).get(cleanup_id)
        if cleanup_request is None:
            msg = f"unknown cleanup_requested: {cleanup_id}"
            raise ValueError(msg)
        projected_payload = cleanup_request.model_dump(mode="json")
        compared_fields = (
            "cleanup_id",
            "file_state_record_id",
            "snapshot_id",
            "execution_id",
            "producer_node_id",
            "snapshot_ref",
            "tree_sha",
            "commit_sha",
            "node_id",
            "lease_id",
            "lease_generation",
            "snapshot_role",
        )
        for field_name in compared_fields:
            if durable_payload.get(field_name) != projected_payload.get(field_name):
                raise ValueError(
                    f"snapshot cleanup outbox intent conflicts with projection: {field_name}"
                )

        if durable_payload.get("snapshot_role") is not None:
            await self.dispatch_managed_snapshot_cleanup(
                item, durable_payload, worktree_lock_held=True
            )
            return

        record_id = durable_payload.get("file_state_record_id")
        if not isinstance(record_id, str):
            msg = f"cleanup_requested missing file_state_record_id: {cleanup_id}"
            raise ValueError(msg)
        compromised_record = file_state_records_view(projection).get(record_id)
        if compromised_record is None:
            msg = f"unknown cleanup file_state record: {record_id}"
            raise ValueError(msg)
        cleanup = await self._run_worktree_boundary(
            apply_cleanup_requested,
            worktree_path=self._worktree_path,
            cleanup_request=durable_payload,
            compromised_record=compromised_record.model_dump(mode="json"),
            lock_held=True,
        )
        result = await self._handle_command_retry_stale(
            item.run_id,
            await self._current_position(item.run_id),
            "record_cleanup_applied",
            {
                "cleanup_id": cleanup.cleanup_id,
                "superseding_file_state_record": cleanup.superseding_file_state_record,
                "deleted_snapshot_ref": cleanup.deleted_snapshot_ref,
            },
        )
        if _rejected_cleanup_already_applied(result.events, cleanup_id):
            return
        rejected = next(
            (
                event
                for event in result.events
                if event.event_type == "command_rejected"
                and event.payload.get("command_type") == "record_cleanup_applied"
            ),
            None,
        )
        if rejected is not None:
            msg = str(rejected.payload.get("reason") or "record_cleanup_applied rejected")
            raise ValueError(msg)

    async def dispatch_managed_snapshot_cleanup(
        self,
        item: OutboxItem,
        payload: dict[str, object],
        *,
        worktree_lock_held: bool = False,
    ) -> None:
        """Delete only the ref named and tree-bound by a managed cleanup fact."""
        if not worktree_lock_held:
            async with self._worktree_execution_lock:
                await self.dispatch_managed_snapshot_cleanup(item, payload, worktree_lock_held=True)
            return
        required = (
            "cleanup_id",
            "snapshot_id",
            "snapshot_ref",
            "tree_sha",
            "commit_sha",
            "node_id",
            "lease_id",
            "snapshot_role",
        )
        values = {key: payload.get(key) for key in required}
        if not all(isinstance(value, str) and value for value in values.values()):
            raise ValueError("managed snapshot cleanup has incomplete ownership identity")
        generation = payload.get("lease_generation")
        if not isinstance(generation, int) or isinstance(generation, bool):
            raise ValueError("managed snapshot cleanup has invalid lease generation")
        deleted = await self._run_worktree_boundary(
            delete_snapshot_ref,
            self._worktree_path,
            str(values["snapshot_id"]),
            expected_ref=str(values["snapshot_ref"]),
            expected_tree_sha=str(values["tree_sha"]),
            expected_commit_sha=str(values["commit_sha"]),
            lock_held=True,
        )
        result = await self._handle_command_retry_stale(
            item.run_id,
            await self._current_position(item.run_id),
            "record_managed_snapshot_cleanup_applied",
            {
                **values,
                "lease_generation": generation,
                "deleted_snapshot_ref": deleted,
            },
        )
        rejected = next(
            (
                event
                for event in result.events
                if event.event_type == "command_rejected"
                and event.payload.get("command_type") == "record_managed_snapshot_cleanup_applied"
            ),
            None,
        )
        if rejected is not None:
            raise ValueError(str(rejected.payload.get("reason") or "managed cleanup rejected"))


def _rejected_cleanup_already_applied(events: list[EventEnvelope], cleanup_id: str) -> bool:
    """Recognize an idempotent regular-cleanup acknowledgement rejection."""
    return any(
        event.event_type == "command_rejected"
        and event.payload.get("command_type") == "record_cleanup_applied"
        and event.payload.get("reason") == f"cleanup already applied: {cleanup_id}"
        for event in events
    )
