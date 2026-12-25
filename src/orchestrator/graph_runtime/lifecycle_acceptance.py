"""Event-sourced graph lifecycle acceptance and physical-operation receipts.

The caller owns the acceptance transaction: one append contains the accepted
obligation and SignalProcessed. Physical quiescence and graph commands happen
after commit; their applied or blocked receipts are separate canonical events.
No helper here commits. JSONL bootstrap restores every obligation and receipt.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, String, bindparam, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model, create_wired_event_store_v2
from orchestrator.workflow import (
    GraphLifecycleObligationAccepted,
    GraphLifecycleObligationResolved,
    SignalProcessed,
)

if TYPE_CHECKING:
    from orchestrator.graph import GraphContinuationFacts

GRAPH_LIFECYCLE_SIGNAL_TYPES = frozenset({"run_start", "resume", "pause", "cancel"})
GRAPH_STOP_SIGNAL_TYPES = frozenset({"pause", "cancel"})


class GraphLifecycleAcceptanceError(ValueError):
    """A signal conflicts with an accepted lifecycle identity."""


class GraphLifecycleObligation(BaseModel):
    """Current state folded from one accepted obligation and its receipts."""

    model_config = ConfigDict(frozen=True)
    obligation_id: str
    run_id: str
    signal_type: Literal["run_start", "resume", "pause", "cancel"]
    enqueued_position: int
    payload: dict[str, Any]
    status: Literal["pending", "applied", "blocked"] = "pending"
    last_error: str | None = None


async def _fold_obligations(
    session: AsyncSession, run_id: str | None = None
) -> dict[str, GraphLifecycleObligation]:
    statement = select(EventV2Model).where(
        EventV2Model.event_type.in_(
            ("graph_lifecycle_obligation_accepted", "graph_lifecycle_obligation_resolved")
        )
    )
    if run_id is not None:
        statement = statement.where(EventV2Model.aggregate_id == run_id)
    rows = (await session.scalars(statement.order_by(EventV2Model.position))).all()
    obligations: dict[str, GraphLifecycleObligation] = {}
    for row in rows:
        payload = json.loads(row.payload)
        if row.event_type == "graph_lifecycle_obligation_accepted":
            event = GraphLifecycleObligationAccepted.model_validate(payload)
            obligations[event.obligation_id] = GraphLifecycleObligation(
                obligation_id=event.obligation_id,
                run_id=event.run_id,
                signal_type=event.signal_type,
                enqueued_position=event.enqueued_position,
                payload=event.payload,
            )
        else:
            event = GraphLifecycleObligationResolved.model_validate(payload)
            prior = obligations.get(event.obligation_id)
            if prior is not None:
                obligations[event.obligation_id] = prior.model_copy(
                    update={"status": event.status, "last_error": event.last_error}
                )
    return obligations


class GraphLifecycleSignalAcceptor:
    """Append obligations and signal acknowledgements without committing."""

    async def accept(
        self,
        session: AsyncSession,
        *,
        run_id: str,
        signal_type: str,
        enqueued_position: int,
        payload: dict[str, Any] | None,
    ) -> GraphLifecycleObligation:
        if signal_type not in GRAPH_LIFECYCLE_SIGNAL_TYPES:
            raise GraphLifecycleAcceptanceError(
                f"unsupported graph lifecycle signal: {signal_type}"
            )
        if not run_id or enqueued_position < 1:
            raise GraphLifecycleAcceptanceError("run_id and positive enqueued_position required")
        accepted_payload = dict(payload or {})
        request_id = accepted_payload.get("operator_request_id")
        if request_id is not None and (
            signal_type != "resume" or not isinstance(request_id, str) or not request_id
        ):
            raise GraphLifecycleAcceptanceError("operator_request_id requires identified resume")

        obligation_id = f"signal:{enqueued_position}"
        existing = (await _fold_obligations(session, run_id)).get(obligation_id)
        if existing is not None:
            if (
                existing.run_id != run_id
                or existing.signal_type != signal_type
                or existing.payload != accepted_payload
            ):
                raise GraphLifecycleAcceptanceError(
                    "lifecycle signal identity was already accepted"
                )
            return existing

        accepted = GraphLifecycleObligationAccepted.model_validate(
            {
                "run_id": run_id,
                "obligation_id": obligation_id,
                "signal_type": signal_type,
                "enqueued_position": enqueued_position,
                "payload": accepted_payload,
            }
        )
        acknowledged = SignalProcessed(
            run_id=run_id,
            event_type="signal_processed",
            enqueued_position=enqueued_position,
        )
        await create_wired_event_store_v2(session).append([accepted, acknowledged])
        return GraphLifecycleObligation(
            obligation_id=obligation_id,
            run_id=run_id,
            signal_type=accepted.signal_type,
            enqueued_position=enqueued_position,
            payload=accepted_payload,
        )

    async def pending(self, session: AsyncSession, run_id: str) -> list[GraphLifecycleObligation]:
        obligations = (await _fold_obligations(session, run_id)).values()
        return sorted(
            (item for item in obligations if item.status != "applied"),
            key=lambda item: item.enqueued_position,
        )

    async def mark_applied(self, session: AsyncSession, obligation_id: str) -> None:
        await self._resolve(session, obligation_id, "applied", None)

    async def mark_blocked(self, session: AsyncSession, obligation_id: str, error: str) -> None:
        await self._resolve(session, obligation_id, "blocked", error)

    async def _resolve(
        self,
        session: AsyncSession,
        obligation_id: str,
        status: Literal["applied", "blocked"],
        error: str | None,
    ) -> None:
        accepted_run_id = await session.scalar(
            select(EventV2Model.aggregate_id)
            .where(
                EventV2Model.event_type == "graph_lifecycle_obligation_accepted",
                func.json_extract(EventV2Model.payload, "$.obligation_id") == obligation_id,
            )
            .limit(1)
        )
        if accepted_run_id is None:
            raise GraphLifecycleAcceptanceError(f"unknown lifecycle obligation: {obligation_id}")
        obligations = await _fold_obligations(session, accepted_run_id)
        current = obligations.get(obligation_id)
        if current is None:
            raise GraphLifecycleAcceptanceError(f"unknown lifecycle obligation: {obligation_id}")
        if current.status == "applied" or (
            current.status == "blocked" and status == "blocked" and current.last_error == error
        ):
            return
        await create_wired_event_store_v2(session).append(
            GraphLifecycleObligationResolved(
                run_id=current.run_id,
                obligation_id=obligation_id,
                status=status,
                last_error=error,
            )
        )


async def pending_graph_lifecycle_run_ids(
    session: AsyncSession, *, include_blocked: bool = False
) -> list[str]:
    """Find accepted work; optionally include blocked obligations for recovery."""
    accepted = EventV2Model.__table__.alias("accepted_lifecycle")
    resolved = EventV2Model.__table__.alias("resolved_lifecycle")
    deleted = EventV2Model.__table__.alias("deleted_lifecycle")
    tombstone = exists(
        select(deleted.c.position).where(
            deleted.c.aggregate_id == accepted.c.aggregate_id,
            deleted.c.event_type == "run_deleted",
        )
    )
    accepted_id = func.json_extract(accepted.c.payload, "$.obligation_id")
    resolved_id = func.json_extract(resolved.c.payload, "$.obligation_id")
    receipt_predicates = [
        resolved.c.aggregate_id == accepted.c.aggregate_id,
        resolved.c.event_type == "graph_lifecycle_obligation_resolved",
        resolved_id == accepted_id,
    ]
    if include_blocked:
        receipt_predicates.append(func.json_extract(resolved.c.payload, "$.status") == "applied")
    receipt = exists(select(resolved.c.position).where(*receipt_predicates))
    run_ids = await session.scalars(
        select(accepted.c.aggregate_id)
        .where(
            accepted.c.event_type == "graph_lifecycle_obligation_accepted",
            ~receipt,
            ~tombstone,
        )
        .distinct()
    )
    return sorted(run_ids)


async def latest_graph_lifecycle_blocked_error(
    session: AsyncSession,
    run_id: str,
    *,
    signal_types: frozenset[str] | None = None,
) -> str | None:
    """Read the latest still-blocked obligation without replaying its event stream."""
    return await session.scalar(_blocked_obligation_statement(signal_types), {"run_id": run_id})


@lru_cache(maxsize=8)
def _blocked_obligation_statement(signal_types: frozenset[str] | None) -> Select[Any]:
    run_id = bindparam("run_id", type_=String())
    accepted = EventV2Model.__table__.alias("accepted_lifecycle")
    blocked = EventV2Model.__table__.alias("blocked_lifecycle")
    later = EventV2Model.__table__.alias("later_lifecycle_receipt")
    accepted_id = func.json_extract(accepted.c.payload, "$.obligation_id")
    blocked_id = func.json_extract(blocked.c.payload, "$.obligation_id")
    later_receipt = exists(
        select(later.c.position).where(
            later.c.aggregate_id == run_id,
            later.c.event_type == "graph_lifecycle_obligation_resolved",
            func.json_extract(later.c.payload, "$.obligation_id") == blocked_id,
            later.c.position > blocked.c.position,
        )
    )
    query = (
        select(func.json_extract(blocked.c.payload, "$.last_error"))
        .select_from(
            blocked.join(
                accepted,
                (accepted.c.aggregate_id == blocked.c.aggregate_id)
                & (accepted.c.event_type == "graph_lifecycle_obligation_accepted")
                & (accepted_id == blocked_id),
            )
        )
        .where(
            blocked.c.aggregate_id == run_id,
            blocked.c.event_type == "graph_lifecycle_obligation_resolved",
            func.json_extract(blocked.c.payload, "$.status") == "blocked",
            ~later_receipt,
        )
        .order_by(func.json_extract(accepted.c.payload, "$.enqueued_position").desc())
        .limit(1)
    )
    if signal_types is not None:
        newest_matching_acceptance = (
            select(func.max(EventV2Model.position))
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_lifecycle_obligation_accepted",
                func.json_extract(EventV2Model.payload, "$.signal_type").in_(signal_types),
            )
            .scalar_subquery()
        )
        query = query.where(accepted.c.position == newest_matching_acceptance)
    return query


async def has_pending_graph_stop(session: AsyncSession, run_id: str) -> bool:
    """Fence queued stops and accepted stops until quiescence and graph apply."""
    return await _has_pending_graph_signals(session, run_id, GRAPH_STOP_SIGNAL_TYPES)


async def has_pending_graph_pause(session: AsyncSession, run_id: str) -> bool:
    """Identify pause intent without treating cancel as a request to retry work."""
    return await _has_pending_graph_signals(session, run_id, frozenset({"pause"}))


async def has_pending_graph_activation(session: AsyncSession, run_id: str) -> bool:
    """Find accepted or queued start/resume intent awaiting its physical effect."""
    return await _has_pending_graph_signals(session, run_id, frozenset({"run_start", "resume"}))


async def read_graph_continuation_facts(
    session: AsyncSession,
    run_id: str,
    *,
    clarification_request_id: str | None = None,
    physical_owner: bool = False,
) -> "GraphContinuationFacts":
    """Read the narrow canonical evidence required by continuation policy."""
    from orchestrator.graph import GraphContinuationFacts, run_state
    from orchestrator.graph_runtime.store import GraphEventStore, graph_aggregate_id

    store = GraphEventStore(session)
    await store.ensure_runtime_projection_checkpoint(run_id)
    projection, _, observed_graph_position = await store.load_projection_with_tail(run_id)
    pause_row = (
        await session.execute(
            select(
                EventV2Model.position,
                func.json_extract(EventV2Model.payload, "$.payload.trigger"),
                func.json_extract(EventV2Model.payload, "$.payload.error_detail"),
                func.json_extract(EventV2Model.payload, "$.payload.lifecycle_obligation_id"),
            )
            .where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                EventV2Model.event_type == "run_lifecycle_changed",
                func.json_extract(EventV2Model.payload, "$.payload.to_state") == "paused",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    ).one_or_none()
    pause_obligation = (
        await session.execute(
            select(
                EventV2Model.position,
                func.json_extract(EventV2Model.payload, "$.enqueued_position"),
                func.json_extract(EventV2Model.payload, "$.payload.clarification_request_id"),
            )
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_lifecycle_obligation_accepted",
                func.json_extract(EventV2Model.payload, "$.signal_type") == "pause",
                func.json_extract(EventV2Model.payload, "$.obligation_id")
                == (pause_row[3] if pause_row is not None else None),
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    ).one_or_none()
    pause_receipt_position = None
    if pause_row is not None and pause_row[3] is not None:
        pause_receipt_position = await session.scalar(
            select(EventV2Model.position)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_lifecycle_obligation_resolved",
                func.json_extract(EventV2Model.payload, "$.obligation_id") == pause_row[3],
                func.json_extract(EventV2Model.payload, "$.status") == "applied",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    processed_positions = select(
        func.json_extract(EventV2Model.payload, "$.enqueued_position")
    ).where(
        EventV2Model.aggregate_id == run_id,
        EventV2Model.event_type == "signal_processed",
    )
    pending_pause = (
        await session.execute(
            select(
                EventV2Model.position,
                func.json_extract(EventV2Model.payload, "$.payload.clarification_request_id"),
            )
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "signal_enqueued",
                func.json_extract(EventV2Model.payload, "$.signal_type") == "pause",
                func.json_extract(EventV2Model.payload, "$.payload.reason").in_(
                    ("awaiting_user_input", "awaiting_clarification")
                ),
                EventV2Model.position.not_in(processed_positions),
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    ).one_or_none()
    pending_pause_position = pending_pause[0] if pending_pause is not None else None
    pending_request_id = pending_pause[1] if pending_pause is not None else None
    if clarification_request_id is not None and pending_request_id != clarification_request_id:
        pending_pause_position = None
        pending_request_id = None
    resume_obligation = None
    resume_edge_position = None
    resume_receipt_position = None
    if pause_row is not None and pause_row[3] is not None and clarification_request_id:
        resume_edge = (
            await session.execute(
                select(
                    EventV2Model.position,
                    func.json_extract(EventV2Model.payload, "$.payload.trigger"),
                )
                .where(
                    EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                    EventV2Model.event_type == "run_lifecycle_changed",
                    func.json_extract(EventV2Model.payload, "$.payload.command_type") == "resume",
                    func.json_extract(EventV2Model.payload, "$.payload.continuation_request_id")
                    == clarification_request_id,
                    func.json_extract(
                        EventV2Model.payload, "$.payload.continuation_pause_obligation_id"
                    )
                    == pause_row[3],
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        ).one_or_none()
        resume_obligation = (
            await session.execute(
                select(
                    EventV2Model.position,
                    func.json_extract(EventV2Model.payload, "$.obligation_id"),
                )
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_lifecycle_obligation_accepted",
                    func.json_extract(EventV2Model.payload, "$.signal_type") == "resume",
                    func.json_extract(EventV2Model.payload, "$.payload.clarification_request_id")
                    == clarification_request_id,
                    func.json_extract(
                        EventV2Model.payload, "$.payload.clarification_pause_obligation_id"
                    )
                    == pause_row[3],
                    func.json_extract(EventV2Model.payload, "$.obligation_id")
                    == (resume_edge[1] if resume_edge is not None else None),
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
        ).one_or_none()
        resume_edge_position = resume_edge[0] if resume_edge is not None else None
        if resume_obligation is not None:
            resume_receipt_position = await session.scalar(
                select(EventV2Model.position)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "graph_lifecycle_obligation_resolved",
                    func.json_extract(EventV2Model.payload, "$.obligation_id")
                    == resume_obligation[1],
                    func.json_extract(EventV2Model.payload, "$.status") == "applied",
                )
                .order_by(EventV2Model.position.desc())
                .limit(1)
            )
    finalization_receipt = await session.scalar(
        select(func.json_extract(EventV2Model.payload, "$.accepted_tree_sha"))
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "run_worktree_commit_completed",
            func.json_extract(EventV2Model.payload, "$.commit_type") == "graph_run_finalization",
        )
        .order_by(EventV2Model.position.desc())
        .limit(1)
    )
    latest_lifecycle_position = await session.scalar(
        select(func.max(EventV2Model.position)).where(
            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
            EventV2Model.event_type == "run_lifecycle_changed",
        )
    )
    return GraphContinuationFacts(
        state=run_state(projection),
        observed_graph_position=observed_graph_position,
        pause_position=pause_obligation[1] if pause_obligation is not None else None,
        pause_obligation_id=pause_row[3] if pause_row is not None else None,
        pause_edge_position=pause_row[0] if pause_row is not None else None,
        pause_receipt_position=pause_receipt_position,
        pause_clarification_request_id=(
            pause_obligation[2] if pause_obligation is not None else None
        ),
        pause_reason=pause_row[1] if pause_row is not None else None,
        pause_error=pause_row[2] if pause_row is not None else None,
        pending_clarification_pause_position=pending_pause_position,
        pending_clarification_request_id=pending_request_id,
        pending_stop=await has_pending_graph_stop(session, run_id),
        pending_activation=await has_pending_graph_activation(session, run_id),
        physical_owner=physical_owner,
        accepted_resume_position=(resume_obligation[0] if resume_obligation else None),
        resume_edge_position=resume_edge_position,
        resume_receipt_position=resume_receipt_position,
        latest_lifecycle_position=latest_lifecycle_position,
        finalization_receipt=(isinstance(finalization_receipt, str) and bool(finalization_receipt)),
    )


async def _has_pending_graph_signals(
    session: AsyncSession, run_id: str, signal_types: frozenset[str]
) -> bool:
    for statement in _pending_signal_statements(signal_types):
        if await session.scalar(statement, {"run_id": run_id}) is not None:
            return True
    return False


@lru_cache(maxsize=8)
def _pending_signal_statements(signal_types: frozenset[str]) -> tuple[Select[Any], Select[Any]]:
    """Find an accepted obligation without its receipt, and a signal not yet processed."""
    run_id = bindparam("run_id", type_=String())
    accepted = EventV2Model.__table__.alias("accepted_stop")
    applied = EventV2Model.__table__.alias("applied_stop")
    accepted_id = func.json_extract(accepted.c.payload, "$.obligation_id")
    applied_id = func.json_extract(applied.c.payload, "$.obligation_id")
    applied_receipt = exists(
        select(applied.c.position).where(
            applied.c.aggregate_id == run_id,
            applied.c.event_type == "graph_lifecycle_obligation_resolved",
            applied_id == accepted_id,
            func.json_extract(applied.c.payload, "$.status") == "applied",
        )
    )
    pending_accepted_stop = (
        select(accepted.c.position)
        .where(
            accepted.c.aggregate_id == run_id,
            accepted.c.event_type == "graph_lifecycle_obligation_accepted",
            func.json_extract(accepted.c.payload, "$.signal_type").in_(signal_types),
            ~applied_receipt,
        )
        .limit(1)
    )
    processed_positions = (
        select(func.json_extract(EventV2Model.payload, "$.enqueued_position"))
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "signal_processed",
        )
        .scalar_subquery()
    )
    pending_signal = (
        select(EventV2Model.position)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "signal_enqueued",
            func.json_extract(EventV2Model.payload, "$.signal_type").in_(signal_types),
            EventV2Model.position.not_in(processed_positions),
        )
        .limit(1)
    )
    return pending_accepted_stop, pending_signal
