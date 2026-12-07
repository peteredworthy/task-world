"""Canonical ownership for check and semantic workspaces across restarts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import (
    ConcurrencyConflictError,
    CommittedSecondaryOutputError,
    EventV2Model,
    SqliteEventStore,
    commit_with_event_outbox,
    create_wired_event_store_v2,
    is_retriable_sqlite_write_conflict,
    retry_committed_secondary_output,
)
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.owned_workspace_paths import owned_workspace_paths
from orchestrator.workflow import GraphCheckWorkspaceObserved, GraphSemanticWorkspaceObserved

SEMANTIC_WORKSPACE_OWNER_LIMIT = 1024
logger = logging.getLogger(__name__)
_OWNER_FIELDS = (
    "event_type",
    "run_id",
    "node_id",
    "execution_id",
    "lease_id",
    "lease_generation",
    "ownership_id",
    "workspace_root",
    "checkout",
)


def same_semantic_workspace_owner(
    first: GraphSemanticWorkspaceObserved, second: GraphSemanticWorkspaceObserved
) -> bool:
    return all(getattr(first, field) == getattr(second, field) for field in _OWNER_FIELDS) and (
        not isinstance(first, GraphCheckWorkspaceObserved)
        or (
            isinstance(second, GraphCheckWorkspaceObserved)
            and first.source_worktree == second.source_worktree
        )
    )


def semantic_workspace_paths(event: GraphSemanticWorkspaceObserved) -> tuple[Path, Path]:
    """Accept only the precise temporary workspace recorded by its owner."""
    return owned_workspace_paths(
        event.workspace_root, event.checkout, ownership_id=event.ownership_id, kind="semantic"
    )


async def latest_workspace_owners(
    sessions: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    after_identity_check: Callable[[], Awaitable[None]] | None = None,
    include_checks: bool = True,
) -> tuple[GraphSemanticWorkspaceObserved, ...]:
    """Read unresolved latest receipts, bounded independently of settled history."""
    unresolved: list[GraphSemanticWorkspaceObserved] = []
    async with sessions() as session:
        # SQLite does not start a physical read transaction for SELECT by
        # default. Keep identity validation and latest selection on one WAL
        # snapshot so a concurrent receipt cannot hide a conflict between them.
        await session.execute(text("BEGIN"))
        if (
            await session.scalar(
                _conflicting_workspace_identity(run_id, include_checks=include_checks)
            )
            is not None
        ):
            raise ProcessQuiescenceError(
                "semantic workspace owner has conflicting durable identities"
            )
        if after_identity_check is not None:
            await after_identity_check()
        rows = await session.stream(_latest_workspace_rows(run_id, include_checks=include_checks))
        async for aggregate_id, event_type, payload in rows:
            event = _validate_latest_workspace(aggregate_id, event_type, payload)
            if event.state != "workspace_settled":
                unresolved.append(event)
                if len(unresolved) > SEMANTIC_WORKSPACE_OWNER_LIMIT:
                    raise ProcessQuiescenceError(
                        "semantic workspace ownership exceeds the recovery bound"
                    )
    return tuple(unresolved)


async def latest_semantic_workspaces(
    sessions: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    after_identity_check: Callable[[], Awaitable[None]] | None = None,
) -> tuple[GraphSemanticWorkspaceObserved, ...]:
    return await latest_workspace_owners(
        sessions, run_id, after_identity_check=after_identity_check, include_checks=False
    )


def _workspace_groups(run_id: str | None, *, include_checks: bool) -> tuple[Any, Any]:
    owner_identity = func.json_array(
        *(
            func.json_extract(EventV2Model.payload, f"$.{field}")
            for field in (
                "run_id",
                "event_type",
                "node_id",
                "execution_id",
                "lease_id",
                "lease_generation",
                "workspace_root",
                "checkout",
                "source_worktree",
            )
        )
    )
    event_types = ["graph_semantic_workspace_observed"]
    if include_checks:
        event_types.append("graph_check_workspace_observed")
    grouped = select(func.max(EventV2Model.position)).where(
        EventV2Model.event_type.in_(event_types)
    )
    if run_id is not None:
        grouped = grouped.where(EventV2Model.aggregate_id == run_id)
    return grouped.group_by(
        EventV2Model.aggregate_id,
        EventV2Model.event_type,
        func.json_extract(EventV2Model.payload, "$.ownership_id"),
    ), owner_identity


def _conflicting_workspace_identity(
    run_id: str | None = None, *, include_checks: bool = True
) -> Any:
    grouped, identity = _workspace_groups(run_id, include_checks=include_checks)
    return grouped.having(func.count(func.distinct(identity)) != 1).limit(1)


def _latest_workspace_rows(run_id: str | None = None, *, include_checks: bool = True) -> Any:
    positions, _identity = _workspace_groups(run_id, include_checks=include_checks)
    return (
        select(EventV2Model.aggregate_id, EventV2Model.event_type, EventV2Model.payload)
        .where(EventV2Model.position.in_(positions))
        .order_by(EventV2Model.position)
    )


def _validate_latest_workspace(
    aggregate_id: str, event_type: str, payload: str
) -> GraphSemanticWorkspaceObserved:
    try:
        model = (
            GraphCheckWorkspaceObserved
            if event_type == "graph_check_workspace_observed"
            else GraphSemanticWorkspaceObserved
        )
        event = model.model_validate_json(payload)
    except ValueError as exc:
        raise ProcessQuiescenceError("semantic workspace receipt is malformed") from exc
    if event.run_id != aggregate_id or event.event_type != event_type:
        raise ProcessQuiescenceError("semantic workspace receipt has a conflicting run identity")
    return event


async def latest_workspace_owner[T: GraphSemanticWorkspaceObserved](
    sessions: async_sessionmaker[AsyncSession],
    run_id: str,
    ownership_id: str,
    model: type[T],
) -> T | None:
    async with sessions() as session:
        row = await session.scalar(
            _owner_receipt(run_id, ownership_id, str(model.model_fields["event_type"].default))
        )
    if row is None:
        return None
    event = model.model_validate_json(row.payload)
    if event.run_id != run_id or event.event_type != row.event_type:
        raise ProcessQuiescenceError("workspace receipt has a conflicting durable identity")
    return event


def _owner_receipt(run_id: str, ownership_id: str, event_type: str) -> Any:
    return (
        select(EventV2Model)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == event_type,
            func.json_extract(EventV2Model.payload, "$.ownership_id") == ownership_id,
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )


async def latest_semantic_workspace(
    sessions: async_sessionmaker[AsyncSession], run_id: str, ownership_id: str
) -> GraphSemanticWorkspaceObserved | None:
    return await latest_workspace_owner(
        sessions, run_id, ownership_id, GraphSemanticWorkspaceObserved
    )


async def has_unsettled_semantic_workspaces(
    sessions: async_sessionmaker[AsyncSession],
    *,
    after_identity_check: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Find any latest unsettled owner without assuming its run's repo identity."""
    async with sessions() as session:
        await session.execute(text("BEGIN"))
        if await session.scalar(_conflicting_workspace_identity()) is not None:
            raise ProcessQuiescenceError(
                "semantic workspace owner has conflicting durable identities"
            )
        if after_identity_check is not None:
            await after_identity_check()
        rows = await session.stream(_latest_workspace_rows())
        async for aggregate_id, event_type, payload in rows:
            if (
                _validate_latest_workspace(aggregate_id, event_type, payload).state
                != "workspace_settled"
            ):
                return True
    return False


async def require_semantic_workspaces_settled(
    sessions: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> None:
    """Refuse finalization while any exact semantic workspace is unresolved."""
    unresolved = await latest_workspace_owners(sessions, run_id)
    for event in unresolved:
        if isinstance(event, GraphCheckWorkspaceObserved):
            raise ProcessQuiescenceError(
                f"check workspace {event.state} is not settled at {event.checkout}: "
                f"{event.reason or 'reconcile check ownership before retrying'}"
            )
        reason = f"semantic workspace {event.state} is not settled at {event.checkout}"
        if now is not None and not event.operator_attention_required:
            recorded = await SemanticWorkspaceOwnership(
                sessions,
                run_id=run_id,
                node_id=event.node_id,
                execution_id=event.execution_id,
                lease_id=event.lease_id,
                lease_generation=event.lease_generation,
                now=now,
                initial=event,
            ).unconfirmed(reason)
            if not recorded:
                current = await latest_semantic_workspace(sessions, run_id, event.ownership_id)
                if (
                    current is not None
                    and same_semantic_workspace_owner(event, current)
                    and current.state == "workspace_settled"
                ):
                    continue
                if current is None:
                    raise ProcessQuiescenceError("semantic workspace ownership disappeared")
                if not same_semantic_workspace_owner(event, current):
                    raise ProcessQuiescenceError("semantic workspace owner identity changed")
                reason = f"semantic workspace {current.state} is not settled at {current.checkout}"
        raise ProcessQuiescenceError(reason)


class SemanticWorkspaceOwnership:
    """Write each physical boundary before it can outlive the current server."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        run_id: str,
        node_id: str,
        execution_id: str,
        lease_id: str,
        lease_generation: int,
        now: Callable[[], datetime],
        initial: GraphSemanticWorkspaceObserved | None = None,
        event_store_factory: Callable[
            [AsyncSession], SqliteEventStore
        ] = create_wired_event_store_v2,
        ownership_id_factory: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self._sessions = sessions
        self._run_id = run_id
        self._node_id = node_id
        self._execution_id = execution_id
        self._lease_id = lease_id
        self._lease_generation = lease_generation
        self._now = now
        self._current = initial
        self._event_store_factory = event_store_factory
        self._ownership_id_factory = ownership_id_factory

    def new_ownership_id(self) -> str:
        return self._ownership_id_factory()

    async def preparing(self, root: Path, *, ownership_id: str | None = None) -> None:
        if self._current is not None:
            raise ProcessQuiescenceError("semantic workspace already has an owner")
        await self._record(
            GraphSemanticWorkspaceObserved(
                timestamp=self._now(),
                run_id=self._run_id,
                node_id=self._node_id,
                execution_id=self._execution_id,
                lease_id=self._lease_id,
                lease_generation=self._lease_generation,
                ownership_id=ownership_id if ownership_id is not None else self.new_ownership_id(),
                state="workspace_preparing",
                workspace_root=str(root),
                checkout=str(root / "snapshot"),
            ),
            require_absent=True,
        )

    def require_workspace(self, root: Path, checkout: Path) -> None:
        if self._current is None:
            raise ProcessQuiescenceError("semantic workspace has no durable owner")
        owned_root, owned_checkout = semantic_workspace_paths(self._current)
        if root.resolve() != owned_root or checkout.resolve() != owned_checkout:
            raise ProcessQuiescenceError("durable semantic workspace identity is invalid")

    async def ready(self) -> None:
        await self._transition("workspace_preparing", "workspace_ready")

    async def cleanup(self) -> None:
        await self._transition("workspace_ready", "workspace_cleanup")

    async def settled(self) -> None:
        await self._transition("workspace_cleanup", "workspace_settled")

    async def settled_without_git(self) -> None:
        await self._transition("workspace_preparing", "workspace_settled")

    async def unconfirmed(self, reason: str) -> bool:
        if self._current is None or self._current.state == "workspace_settled":
            raise ProcessQuiescenceError("semantic workspace has no unresolved owner")
        return await self._record(
            self._current.model_copy(
                update={
                    "timestamp": self._now(),
                    "reason": reason[:1000],
                    "operator_attention_required": True,
                }
            ),
            expected=self._current,
        )

    async def _transition(self, expected: str, state: str) -> None:
        if self._current is None or self._current.state != expected:
            raise ProcessQuiescenceError("semantic workspace ownership transition is invalid")
        event = type(self._current).model_validate(
            {
                **self._current.model_dump(),
                "timestamp": self._now(),
                "state": state,
                "reason": None,
                "operator_attention_required": False,
            }
        )
        if not await self._record(event, expected=self._current):
            raise ProcessQuiescenceError("semantic workspace owner changed during transition")

    async def _record(
        self,
        event: GraphSemanticWorkspaceObserved,
        *,
        expected: GraphSemanticWorkspaceObserved | None = None,
        require_absent: bool = False,
    ) -> bool:
        async def persist() -> bool:
            while True:
                try:
                    async with self._sessions() as session:
                        if expected is not None or require_absent:
                            # Serialize the read and append with all other SQL
                            # writers: a stale attention or cleanup receipt may
                            # never resurrect an already settled workspace.
                            await session.execute(text("BEGIN IMMEDIATE"))
                            row = await session.scalar(
                                _owner_receipt(event.run_id, event.ownership_id, event.event_type)
                            )
                            current = (
                                _validate_latest_workspace(
                                    row.aggregate_id, row.event_type, row.payload
                                )
                                if row is not None
                                else None
                            )
                            if require_absent and current is not None:
                                raise ProcessQuiescenceError(
                                    "semantic workspace ownership ID already exists"
                                )
                            if expected is not None and (
                                current is None
                                or not same_semantic_workspace_owner(current, expected)
                                or current.state != expected.state
                                or (
                                    isinstance(expected, GraphCheckWorkspaceObserved)
                                    and current != expected
                                )
                            ):
                                await session.rollback()
                                return False
                        await self._event_store_factory(session).append(event)
                        try:
                            await commit_with_event_outbox(session)
                        except CommittedSecondaryOutputError as error:
                            # SQL already committed. Retain and retry the exact
                            # observer batches; never append this receipt twice.
                            while True:
                                try:
                                    await retry_committed_secondary_output(error)
                                    break
                                except CommittedSecondaryOutputError as retry_error:
                                    error = retry_error
                                    logger.warning(
                                        "Semantic workspace receipt committed but its secondary "
                                        "output remains unavailable; retaining ownership"
                                    )
                                    await asyncio.sleep(0.1)
                    return True
                except (ConcurrencyConflictError, OperationalError) as exc:
                    cause = exc.__cause__ if isinstance(exc, ConcurrencyConflictError) else exc
                    if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                        cause
                    ):
                        raise
                    await asyncio.sleep(0.1)

        task = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            written = task.result()
            if written:
                self._current = event
            raise
        written = task.result()
        if written:
            self._current = event
        return written
