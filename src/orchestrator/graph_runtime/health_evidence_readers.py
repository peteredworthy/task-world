"""Bounded runtime readers for graph health and evidence digests.

These readers own only bounded query families.  They receive the caller's
session, never a GraphEventStore, and never repair read models or commit.
"""

from __future__ import annotations

from functools import lru_cache
import json
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import (
    JSON,
    ColumnElement,
    LargeBinary,
    String,
    and_,
    bindparam,
    case,
    cast as sql_cast,
    exists,
    func,
    not_,
    or_,
    select,
    true,
    type_coerce,
)
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    GraphArtifactReferenceModel,
    GraphNodeDetailCollectionFactModel,
    GraphOutboxModel,
    GraphTopologyViewEntryModel,
    GraphFinalBlockerViewEntryModel,
    GraphRegionViewEntryModel,
    GraphEventSummaryModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
    GraphProjectionCheckpointModel,
    GraphProjectionSnapshotModel,
    GraphRuntimeSupervisionModel,
)
from orchestrator.graph import EventEnvelope
from orchestrator.graph_runtime.store import (
    BoundedGraphHealth,
    BoundedNodeEvidence,
    EvidenceDigestNodeSummary,
    EvidenceDigestReadModel,
    GRAPH_EVENT_PAYLOAD_BYTES,
    MAX_EVIDENCE_DIGEST_EVENTS_PER_NODE,
    MAX_EVIDENCE_DIGEST_LEASE_IDENTITIES_PER_NODE,
    MAX_SUMMARY_CANDIDATE_ID_BYTES,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)


def _json_utf8_byte_length(value: Any) -> Any:
    """Return the database UTF-8 byte length of a JSON text expression."""
    return func.length(sql_cast(value, LargeBinary))


def _bounded_health_verifier_result(row: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "node_id": str(row["node_id"]),
        "candidate_id": str(row["candidate_id"]),
        "verdict": "passed" if row["event_type"] == "verification_passed" else "failed",
    }
    if row["candidate_id_hashed"]:
        result["candidate_id_hashed"] = True
        original_chars = row["candidate_id_original_chars"]
        original_bytes = row["candidate_id_original_bytes"]
        candidate_id_sha256 = row["candidate_id_sha256"]
        if isinstance(original_chars, int):
            result["candidate_id_original_chars"] = original_chars
        if isinstance(original_bytes, int):
            result["candidate_id_original_bytes"] = original_bytes
        if isinstance(candidate_id_sha256, str):
            result["candidate_id_sha256"] = candidate_id_sha256
    return result


class GraphHistoryIntegrity(BaseModel, frozen=True):
    """Scalar proof that authority is contiguous and has not lost known history."""

    event_count: int
    position: int
    complete: bool
    summary_count: int
    summary_position: int


@lru_cache(maxsize=16)
def _history_statement(
    *,
    owner_model: Any = None,
    include_finalization_receipt: bool = False,
    guard_owner_until_complete: bool = False,
    owner_as_stored: bool = False,
) -> Any:
    """Build bounded scalar integrity facts without decoding history or caches.

    Every command runs this statement and only the bound ``run_id`` and
    ``aggregate_id`` differ, so each shape is assembled once.
    """
    run_id = bindparam("run_id", type_=String)
    aggregate_id = bindparam("aggregate_id", type_=String)
    authority = (
        select(
            func.count().label("event_count"),
            func.coalesce(func.min(EventV2Model.version), 0).label("first_position"),
            func.coalesce(func.max(EventV2Model.version), 0).label("position"),
        )
        .where(EventV2Model.aggregate_id == aggregate_id)
        .subquery()
    )
    summaries = (
        select(
            func.count().label("summary_count"),
            func.coalesce(func.max(GraphEventSummaryModel.position), 0).label("summary_position"),
        )
        .where(GraphEventSummaryModel.run_id == run_id)
        .subquery()
    )
    position = authority.c.position
    evidence: list[ColumnElement[bool]] = [
        exists(select(1).where(model.run_id == run_id, column > position).correlate(authority))
        for model, column in (
            (GraphEventSummaryModel, GraphEventSummaryModel.position),
            (GraphArtifactReferenceModel, GraphArtifactReferenceModel.position),
            (GraphNodeDetailSummaryModel, GraphNodeDetailSummaryModel.position),
            (GraphNodeDetailCollectionFactModel, GraphNodeDetailCollectionFactModel.position),
            (GraphProjectionCheckpointModel, GraphProjectionCheckpointModel.position),
            (GraphProjectionSnapshotModel, GraphProjectionSnapshotModel.position),
            (GraphArchivalViewCheckpointModel, GraphArchivalViewCheckpointModel.position),
            (
                GraphArchivalViewCheckpointModel,
                GraphArchivalViewCheckpointModel.target_position,
            ),
            (
                GraphNodeDetailSummaryCheckpointModel,
                GraphNodeDetailSummaryCheckpointModel.position,
            ),
            (GraphRuntimeSupervisionModel, GraphRuntimeSupervisionModel.observed_position),
        )
    ]
    evidence.extend(
        and_(position == 0, exists(select(1).where(model.run_id == run_id).correlate(authority)))
        for model in (
            GraphOutboxModel,
            GraphTopologyViewEntryModel,
            GraphFinalBlockerViewEntryModel,
            GraphRegionViewEntryModel,
        )
    )
    if include_finalization_receipt:
        evidence.append(
            and_(
                position == 0,
                exists(
                    select(1).where(
                        EventV2Model.aggregate_id == run_id,
                        EventV2Model.event_type == "run_worktree_commit_completed",
                        func.json_extract(EventV2Model.payload, "$.commit_type")
                        == "graph_run_finalization",
                        func.json_extract(EventV2Model.payload, "$.accepted_tree_sha").is_not(None),
                    )
                ),
            )
        )
    complete = and_(
        authority.c.event_count == position,
        or_(authority.c.event_count == 0, authority.c.first_position == 1),
        not_(or_(*evidence)),
    )
    statement = select(
        authority.c.event_count,
        position,
        complete.label("complete"),
        summaries.c.summary_count,
        summaries.c.summary_position,
    ).select_from(authority.join(summaries, true()))
    if owner_model is not None:
        owner_match = owner_model.run_id == run_id
        if guard_owner_until_complete:
            # An invalid JSON owner must not be materialized before its
            # authority proof has passed. For an empty head, the first
            # query is only preliminary: the second query also checks for
            # an orphaned finalization receipt.
            owner_match = and_(owner_match, complete)
            if not include_finalization_receipt:
                owner_match = and_(owner_match, position > 0)
        if owner_as_stored:
            return statement.add_columns(
                *(
                    type_coerce(column, String).label(column.key)
                    if isinstance(column.type, JSON)
                    else column
                    for column in owner_model.__table__.columns
                )
            ).outerjoin(owner_model, owner_match)
        statement = (
            statement.add_columns(owner_model)
            .outerjoin(owner_model, owner_match)
            .execution_options(populate_existing=True)
        )
    return statement


class GraphHealthEvidenceReader:
    """Read bounded health and evidence facts through an injected session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def read_bounded_graph_health(
        self,
        run_id: str,
        detail_limit: int = 20,
    ) -> BoundedGraphHealth:
        """Read only compact, bounded facts suitable for graph health.

        Scalar authority count/positions and graph-owned high-water positions
        prove whether compact summaries still cover complete history. No event
        payload, projection snapshot body, or checkpoint body is selected here.
        If that proof fails, callers expose unavailable facts without replaying
        history on the request path.
        """
        if detail_limit < 1:
            raise ValueError("detail_limit must be positive")
        event_position, summaries_complete, run_state = await self.read_bounded_run_state(run_id)
        if not summaries_complete:
            return BoundedGraphHealth(
                event_count=event_position,
                summaries_complete=False,
                run_state=None,
                failed_nodes=(),
                failed_nodes_total=None,
                failed_nodes_truncated=False,
                patches_accepted=None,
                patches_rejected=None,
                patch_decisions=(),
                patch_decisions_total=None,
                patch_decisions_truncated=False,
                verifier_passed=None,
                verifier_failed=None,
                verifier_results=(),
                verifier_results_total=None,
                verifier_results_truncated=False,
            )
        if event_position == 0:
            return BoundedGraphHealth(
                event_count=0,
                summaries_complete=True,
                run_state=None,
                failed_nodes=(),
                failed_nodes_total=0,
                failed_nodes_truncated=False,
                patches_accepted=0,
                patches_rejected=0,
                patch_decisions=(),
                patch_decisions_total=0,
                patch_decisions_truncated=False,
                verifier_passed=0,
                verifier_failed=0,
                verifier_results=(),
                verifier_results_total=0,
                verifier_results_truncated=False,
            )
        failed_nodes, failed_nodes_total = await self._bounded_health_failed_nodes(
            run_id, detail_limit
        )
        patches = await self._bounded_health_patch_facts(run_id, detail_limit)
        verifiers = await self._bounded_health_verifier_facts(run_id, detail_limit)
        return BoundedGraphHealth(
            event_count=event_position,
            summaries_complete=True,
            run_state=run_state,
            failed_nodes=failed_nodes,
            failed_nodes_total=failed_nodes_total,
            failed_nodes_truncated=failed_nodes_total > detail_limit,
            patches_accepted=patches[0],
            patches_rejected=patches[1],
            patch_decisions=patches[2],
            patch_decisions_total=patches[3],
            patch_decisions_truncated=patches[3] > detail_limit,
            verifier_passed=verifiers[0],
            verifier_failed=verifiers[1],
            verifier_results=verifiers[2],
            verifier_results_total=verifiers[3],
            verifier_results_truncated=verifiers[3] > detail_limit,
        )

    async def read_bounded_run_state(self, run_id: str) -> tuple[int, bool, str | None]:
        """Read a run's position, whether its summaries are complete, and then its state."""
        integrity = await self.read_history_integrity(run_id)
        summaries_complete = (
            integrity.complete
            and integrity.event_count == integrity.summary_count
            and integrity.position == integrity.summary_position
            and not await self._has_over_budget_summary_candidate_id(run_id)
        )
        run_state = await self._bounded_health_run_state(run_id) if summaries_complete else None
        return integrity.position, summaries_complete, run_state

    async def read_history_integrity(self, run_id: str) -> GraphHistoryIntegrity:
        """Read authority, retained positions and summary parity in one SQL snapshot."""
        integrity, _ = await self._read_history_state(run_id)
        return integrity

    async def require_current_history_position(self, run_id: str, *, owner: str) -> int:
        """Return current position only when empty/current facts are trustworthy."""
        integrity = await self.read_history_integrity(run_id)
        self._require_complete(run_id, integrity, owner=owner)
        return integrity.position

    async def read_current_owner(
        self,
        run_id: str,
        model: Any,
        *,
        owner: str,
        guard_owner_until_complete: bool = False,
    ) -> tuple[int, Any]:
        """Read an owner row and its authority proof at the same database instant.

        A healthy concurrent append must not pair an older authority position
        with a newer owner row, or the reverse. Refresh identity-mapped rows
        from this statement rather than comparing them with later queries.
        A guarded owner is materialized only when this statement proves the
        history complete, including the finalization check for an empty head.
        """
        integrity, row = await self._read_history_state(
            run_id, owner_model=model, guard_owner_until_complete=guard_owner_until_complete
        )
        self._require_complete(run_id, integrity, owner=owner)
        return integrity.position, row

    async def read_current_owner_as_stored(
        self, run_id: str, model: Any, *, owner: str
    ) -> tuple[int, dict[str, Any] | None]:
        """Read a guarded owner like ``read_current_owner``, with JSON left as text."""
        integrity, columns = await self._read_history_state(
            run_id, owner_model=model, guard_owner_until_complete=True, owner_as_stored=True
        )
        self._require_complete(run_id, integrity, owner=owner)
        return integrity.position, columns if columns["run_id"] is not None else None

    @staticmethod
    def _require_complete(run_id: str, integrity: GraphHistoryIntegrity, *, owner: str) -> None:
        if not integrity.complete:
            raise GraphReadModelUnavailable(
                run_id, owner, "history_incomplete", current_position=integrity.position
            )

    async def _read_history_state(
        self,
        run_id: str,
        *,
        owner_model: Any = None,
        guard_owner_until_complete: bool = False,
        owner_as_stored: bool = False,
    ) -> tuple[GraphHistoryIntegrity, Any]:
        row = (
            await self._session.execute(
                _history_statement(
                    owner_model=owner_model,
                    guard_owner_until_complete=guard_owner_until_complete,
                    owner_as_stored=owner_as_stored,
                ),
                {"run_id": run_id, "aggregate_id": graph_aggregate_id(run_id)},
            )
        ).one()
        if int(row.position) == 0:
            # Only empty streams need the workflow finalization receipt probe.
            # Re-read all scalar facts together so a concurrent seed cannot be
            # mistaken for erased authority while checking that receipt.
            row = (
                await self._session.execute(
                    _history_statement(
                        owner_model=owner_model,
                        include_finalization_receipt=True,
                        guard_owner_until_complete=guard_owner_until_complete,
                        owner_as_stored=owner_as_stored,
                    ),
                    {"run_id": run_id, "aggregate_id": graph_aggregate_id(run_id)},
                )
            ).one()
        integrity = GraphHistoryIntegrity(
            event_count=int(row.event_count),
            position=int(row.position),
            complete=bool(row.complete),
            summary_count=int(row.summary_count),
            summary_position=int(row.summary_position),
        )
        if owner_as_stored:
            columns = owner_model.__table__.columns.keys()
            return integrity, dict(zip(columns, row[-len(columns) :], strict=True))
        return integrity, row[-1] if owner_model is not None else None

    async def _has_over_budget_summary_candidate_id(self, run_id: str) -> bool:
        """Reject legacy compact rows that can leak an unbounded candidate ID."""
        candidate_id = func.json_extract(GraphEventSummaryModel.payload, "$.candidate_id")
        count = await self._session.scalar(
            select(func.count())
            .select_from(GraphEventSummaryModel)
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(
                GraphEventSummaryModel.event_type.in_(
                    ("verification_passed", "verification_failed")
                )
            )
            .where(candidate_id.is_not(None))
            .where(func.length(func.hex(candidate_id)) > MAX_SUMMARY_CANDIDATE_ID_BYTES * 2)
        )
        return bool(count)

    async def _bounded_health_run_state(self, run_id: str) -> str | None:
        result = await self._session.execute(
            select(func.json_extract(GraphEventSummaryModel.payload, "$.to_state"))
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "run_lifecycle_changed")
            .order_by(
                GraphEventSummaryModel.position.desc(), GraphEventSummaryModel.event_id.desc()
            )
            .limit(1)
        )
        value = result.scalar_one_or_none()
        return value if isinstance(value, str) else None

    async def _bounded_health_failed_nodes(
        self, run_id: str, detail_limit: int
    ) -> tuple[tuple[dict[str, Any], ...], int]:
        """Return nodes whose latest compact state is currently failed."""
        created_node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        created_state = func.json_extract(GraphEventSummaryModel.payload, "$.state")
        creations_ranked = (
            select(
                created_node_id.label("node_id"),
                created_state.label("state"),
                func.row_number()
                .over(
                    partition_by=created_node_id,
                    order_by=(
                        GraphEventSummaryModel.position.asc(),
                        GraphEventSummaryModel.event_id.asc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_created")
            .where(created_node_id.is_not(None))
            .subquery()
        )
        creations = (
            select(creations_ranked.c.node_id, creations_ranked.c.state)
            .where(creations_ranked.c.row_number == 1)
            .subquery()
        )
        changed_node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        changed_state = func.json_extract(GraphEventSummaryModel.payload, "$.new_state")
        changed_reason = func.coalesce(
            func.json_extract(GraphEventSummaryModel.payload, "$.reason"),
            func.json_extract(GraphEventSummaryModel.payload, "$.trigger"),
            "failed",
        )
        changes_ranked = (
            select(
                changed_node_id.label("node_id"),
                changed_state.label("state"),
                changed_reason.label("reason"),
                func.row_number()
                .over(
                    partition_by=changed_node_id,
                    order_by=(
                        GraphEventSummaryModel.position.desc(),
                        GraphEventSummaryModel.event_id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_state_changed")
            .where(changed_node_id.is_not(None))
            .subquery()
        )
        latest_changes = (
            select(
                changes_ranked.c.node_id,
                changes_ranked.c.state,
                changes_ranked.c.reason,
            )
            .where(changes_ranked.c.row_number == 1)
            .subquery()
        )
        current = (
            select(
                creations.c.node_id,
                func.coalesce(latest_changes.c.state, creations.c.state).label("state"),
                latest_changes.c.reason.label("reason"),
            )
            .select_from(creations)
            .outerjoin(latest_changes, latest_changes.c.node_id == creations.c.node_id)
            .subquery()
        )
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(current).where(current.c.state == "failed")
            )
            or 0
        )
        rows = (
            (
                await self._session.execute(
                    select(current.c.node_id, current.c.reason)
                    .where(current.c.state == "failed")
                    .order_by(current.c.node_id)
                    .limit(detail_limit)
                )
            )
            .mappings()
            .all()
        )
        return (
            tuple(
                {
                    "node_id": str(row["node_id"]),
                    "reason": row["reason"] if isinstance(row["reason"], str) else "failed",
                }
                for row in rows
            ),
            total,
        )

    async def _bounded_health_patch_facts(
        self, run_id: str, detail_limit: int
    ) -> tuple[int, int, tuple[dict[str, Any], ...], int]:
        patch_id = func.json_extract(GraphEventSummaryModel.payload, "$.patch_id")
        ranked = (
            select(
                GraphEventSummaryModel.event_type.label("event_type"),
                patch_id.label("patch_id"),
                func.json_extract(GraphEventSummaryModel.payload, "$.reason").label("reason"),
                GraphEventSummaryModel.position.label("position"),
                func.row_number()
                .over(
                    partition_by=patch_id,
                    order_by=(
                        GraphEventSummaryModel.position.desc(),
                        GraphEventSummaryModel.event_id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(
                GraphEventSummaryModel.event_type.in_(
                    ("graph_patch_accepted", "graph_patch_rejected")
                )
            )
            .where(patch_id.is_not(None))
            .subquery()
        )
        aggregate = (
            await self._session.execute(
                select(
                    func.sum(case((ranked.c.event_type == "graph_patch_accepted", 1), else_=0)),
                    func.sum(case((ranked.c.event_type == "graph_patch_rejected", 1), else_=0)),
                    func.count(),
                ).where(ranked.c.row_number == 1)
            )
        ).one()
        rows = (
            (
                await self._session.execute(
                    select(ranked)
                    .where(ranked.c.row_number == 1)
                    .order_by(ranked.c.position.desc(), ranked.c.patch_id.desc())
                    .limit(detail_limit + 1)
                )
            )
            .mappings()
            .all()
        )
        return (
            int(aggregate[0] or 0),
            int(aggregate[1] or 0),
            tuple(
                {
                    "patch_id": str(row["patch_id"]),
                    "decision": "accepted"
                    if row["event_type"] == "graph_patch_accepted"
                    else "rejected",
                    "reason": row["reason"] if isinstance(row["reason"], str) else None,
                }
                for row in reversed(rows[:detail_limit])
            ),
            int(aggregate[2] or 0),
        )

    async def _bounded_health_verifier_facts(
        self, run_id: str, detail_limit: int
    ) -> tuple[int, int, tuple[dict[str, Any], ...], int]:
        node_id = func.json_extract(GraphEventSummaryModel.payload, "$.verifier_node_id")
        candidate_id = func.json_extract(GraphEventSummaryModel.payload, "$.candidate_id")
        candidate_id_hashed = func.json_extract(
            GraphEventSummaryModel.payload, "$.candidate_id_hashed"
        )
        candidate_id_namespace = func.coalesce(candidate_id_hashed, 0)
        candidate_id_original_chars = func.json_extract(
            GraphEventSummaryModel.payload, "$.candidate_id_original_chars"
        )
        candidate_id_original_bytes = func.json_extract(
            GraphEventSummaryModel.payload, "$.candidate_id_original_bytes"
        )
        candidate_id_sha256 = func.json_extract(
            GraphEventSummaryModel.payload, "$.candidate_id_sha256"
        )
        ranked = (
            select(
                GraphEventSummaryModel.event_type.label("event_type"),
                node_id.label("node_id"),
                candidate_id.label("candidate_id"),
                candidate_id_hashed.label("candidate_id_hashed"),
                candidate_id_original_chars.label("candidate_id_original_chars"),
                candidate_id_original_bytes.label("candidate_id_original_bytes"),
                candidate_id_sha256.label("candidate_id_sha256"),
                GraphEventSummaryModel.position.label("position"),
                func.row_number()
                .over(
                    partition_by=(node_id, candidate_id, candidate_id_namespace),
                    order_by=(
                        GraphEventSummaryModel.position.desc(),
                        GraphEventSummaryModel.event_id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(
                GraphEventSummaryModel.event_type.in_(
                    ("verification_passed", "verification_failed")
                )
            )
            .where(node_id.is_not(None))
            .where(candidate_id.is_not(None))
            .subquery()
        )
        aggregate = (
            await self._session.execute(
                select(
                    func.sum(case((ranked.c.event_type == "verification_passed", 1), else_=0)),
                    func.sum(case((ranked.c.event_type == "verification_failed", 1), else_=0)),
                    func.count(),
                ).where(ranked.c.row_number == 1)
            )
        ).one()
        rows = (
            (
                await self._session.execute(
                    select(ranked)
                    .where(ranked.c.row_number == 1)
                    .order_by(
                        ranked.c.position.desc(),
                        ranked.c.node_id.desc(),
                        ranked.c.candidate_id.desc(),
                    )
                    .limit(detail_limit + 1)
                )
            )
            .mappings()
            .all()
        )
        return (
            int(aggregate[0] or 0),
            int(aggregate[1] or 0),
            tuple(_bounded_health_verifier_result(row) for row in reversed(rows[:detail_limit])),
            int(aggregate[2] or 0),
        )

    async def read_bounded_node_evidence(
        self,
        run_id: str,
        node_ids: tuple[str, ...],
        *,
        per_node_cap: int = MAX_EVIDENCE_DIGEST_EVENTS_PER_NODE,
    ) -> BoundedNodeEvidence:
        """Read at most ``per_node_cap + 1`` relevant facts for each node.

        This intentionally does not use ``read_run`` or a projection rebuild.
        The SQL predicate first limits event types and then uses a guarded JSON
        extraction for the node ownership field.  Thus unrelated rows (even
        rows with malformed JSON) are never deserialized by this read path.
        """
        selected_ids = tuple(sorted(set(node_ids)))
        if not selected_ids:
            return BoundedNodeEvidence(
                events_by_node={},
                lease_ids_by_node={},
                truncated_node_ids=frozenset(),
            )
        if per_node_cap < 1:
            raise ValueError("per_node_cap must be positive")

        direct_types = frozenset(
            {
                "node_created",
                "node_state_changed",
                "lease_granted",
                "lease_renewed",
                "lease_suspended",
                "lease_released",
                "lease_revoked",
                "lease_expired",
            }
        )
        lease_lifecycle_types = frozenset(
            {
                "lease_granted",
                "lease_renewed",
                "lease_suspended",
                "lease_released",
                "lease_revoked",
                "lease_expired",
            }
        )
        producer_types = frozenset({"output_record_accepted", "file_state_accepted"})
        valid_payload = func.json_valid(EventV2Model.payload) == 1
        direct_node_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.node_id")),
            else_=None,
        )
        producer_node_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.producer_node_id")),
            else_=None,
        )
        owner_node_id = case(
            (EventV2Model.event_type.in_(direct_types), direct_node_id),
            (EventV2Model.event_type.in_(producer_types), producer_node_id),
            else_=None,
        )
        lease_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.lease_id")),
            else_=None,
        )
        # A node identity is required for display, but current lease facts must
        # win over old output history.  Within the bounded window, retain the
        # creation row first, then newest lifecycle rows, then chronological
        # ordinary evidence.  A truncated window is still explicitly partial.
        evidence_priority = case(
            (EventV2Model.event_type == "node_created", 0),
            (EventV2Model.event_type.in_(lease_lifecycle_types), 1),
            else_=2,
        )
        lifecycle_position = case(
            (EventV2Model.event_type.in_(lease_lifecycle_types), EventV2Model.version),
            else_=0,
        )
        events_by_node: dict[str, tuple[EventEnvelope, ...]] = {}
        lease_ids_by_node: dict[str, frozenset[str]] = {}
        truncated: set[str] = set()
        # Evidence bodies are not part of the digest read model.  Never select
        # an oversized raw envelope merely to find out later that it cannot be
        # represented.  The CASE keeps it in SQLite; a skipped body marks its
        # owning node partial below, which is the existing truthful digest
        # behavior for malformed selected facts.
        raw_payload_size = _json_utf8_byte_length(EventV2Model.payload)
        bounded_raw_payload = case(
            (raw_payload_size <= GRAPH_EVENT_PAYLOAD_BYTES, EventV2Model.payload),
            else_=None,
        ).label("bounded_payload")
        for node_id in selected_ids:
            # Terminal lifecycle payloads are allowed to omit ``node_id``.
            # Associate them through bounded canonical grant identities rather
            # than widening this read to all lease lifecycle history.
            grant_node_id = case(
                (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.node_id")),
                else_=None,
            )
            lease_identity_result = await self._session.execute(
                select(lease_id.label("lease_id"), func.max(EventV2Model.version).label("position"))
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                .where(EventV2Model.event_type == "lease_granted")
                .where(grant_node_id == node_id)
                .where(lease_id.is_not(None))
                .group_by(lease_id)
                .order_by(func.max(EventV2Model.version).desc(), lease_id)
                .limit(MAX_EVIDENCE_DIGEST_LEASE_IDENTITIES_PER_NODE + 1)
            )
            lease_identity_rows = list(lease_identity_result)
            if len(lease_identity_rows) > MAX_EVIDENCE_DIGEST_LEASE_IDENTITIES_PER_NODE:
                truncated.add(node_id)
                lease_identity_rows = lease_identity_rows[
                    :MAX_EVIDENCE_DIGEST_LEASE_IDENTITIES_PER_NODE
                ]
            lease_ids = tuple(
                str(row.lease_id) for row in lease_identity_rows if isinstance(row.lease_id, str)
            )
            lease_ids_by_node[node_id] = frozenset(lease_ids)
            association = owner_node_id == node_id
            if lease_ids:
                association = association | (
                    EventV2Model.event_type.in_(lease_lifecycle_types) & lease_id.in_(lease_ids)
                )
            result = await self._session.execute(
                select(EventV2Model.version, bounded_raw_payload)
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                .where(EventV2Model.event_type.in_(direct_types | producer_types))
                .where(association)
                .order_by(evidence_priority, lifecycle_position.desc(), EventV2Model.version)
                .limit(per_node_cap + 1)
            )
            rows = list(result)
            if len(rows) > per_node_cap:
                truncated.add(node_id)
                rows = rows[:per_node_cap]
            parsed: list[EventEnvelope] = []
            for row in rows:
                if row.bounded_payload is None:
                    # The selected event is relevant but its body is over the
                    # hard decode cap.  Do not materialize it; make the
                    # representative evidence explicitly partial instead.
                    truncated.add(node_id)
                    continue
                try:
                    parsed.append(
                        EventEnvelope.model_validate(json.loads(str(row.bounded_payload)))
                    )
                except (json.JSONDecodeError, ValidationError):
                    # A selected corrupt fact is unavailable, rather than a
                    # reason to make the whole digest unavailable.
                    truncated.add(node_id)
            events_by_node[node_id] = tuple(parsed)
        return BoundedNodeEvidence(
            events_by_node=events_by_node,
            lease_ids_by_node=lease_ids_by_node,
            truncated_node_ids=frozenset(truncated),
        )

    async def read_evidence_digest_read_model(
        self,
        run_id: str,
        *,
        max_nodes: int,
    ) -> EvidenceDigestReadModel:
        """Return bounded digest facts without loading a projection checkpoint.

        Node rows are the current-state read model.  Deferred and lease facts
        use SQL windows over the compact event-summary table, so history may be
        scanned by SQLite but only aggregate rows and at most ``max_nodes``
        node summaries cross the database boundary.
        """
        selected_result = await self._session.execute(
            select(
                GraphNodeDetailSummaryModel.node_id,
                GraphNodeDetailSummaryModel.state,
                GraphNodeDetailSummaryModel.role,
            )
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
            .order_by(GraphNodeDetailSummaryModel.node_id)
            .limit(max_nodes)
        )
        selected = list(selected_result)
        if not selected:
            selected = await self._fallback_digest_nodes_from_event_summaries(run_id, max_nodes)
        node_ids = tuple(str(row.node_id) for row in selected)
        deferred_by_node = await self._latest_digest_deferred_reasons(run_id, node_ids)
        summaries = tuple(
            EvidenceDigestNodeSummary(
                node_id=str(row.node_id),
                state=row.state if isinstance(getattr(row, "state", None), str) else None,
                role=row.role if isinstance(row.role, str) else None,
                deferred_reason=deferred_by_node.get(str(row.node_id)),
            )
            for row in selected
        )
        (
            ready_count,
            blocked_count,
            waiting_resource_count,
            waiting_gate_count,
        ) = await self._digest_scheduler_counts(run_id)
        active_lease_count, suspended_lease_count = await self._digest_lease_counts(run_id)
        blockers = await self._digest_scheduler_blockers(run_id, limit=100)
        return EvidenceDigestReadModel(
            node_summaries=summaries,
            ready_count=ready_count,
            blocked_count=blocked_count,
            waiting_resource_count=waiting_resource_count,
            waiting_gate_count=waiting_gate_count,
            active_lease_count=active_lease_count,
            suspended_lease_count=suspended_lease_count,
            blockers=blockers,
        )

    async def _fallback_digest_nodes_from_event_summaries(
        self,
        run_id: str,
        max_nodes: int,
    ) -> list[Any]:
        """Bounded compatibility path when disposable node rows are absent.

        Event summaries are compact.  The CTE first reduces repeated
        ``node_created`` enrichments to one identity row per node, preserving
        the earliest immutable creation state and first explicitly supplied
        role (the same merge direction used by ``merge_node_created``).  A
        later ``node_state_changed`` supersedes that initial state.  Only the
        final unique-node window crosses the database boundary.
        """
        node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        role = func.json_extract(GraphEventSummaryModel.payload, "$.role")
        initial_state = func.json_extract(GraphEventSummaryModel.payload, "$.state")
        creations_ranked = (
            select(
                node_id.label("node_id"),
                initial_state.label("initial_state"),
                func.row_number()
                .over(
                    partition_by=node_id,
                    order_by=(
                        GraphEventSummaryModel.position.asc(),
                        GraphEventSummaryModel.event_id.asc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_created")
            .where(node_id.is_not(None))
            .subquery()
        )
        creations = (
            select(creations_ranked.c.node_id, creations_ranked.c.initial_state)
            .where(creations_ranked.c.row_number == 1)
            .subquery()
        )
        roles_ranked = (
            select(
                node_id.label("node_id"),
                role.label("role"),
                func.row_number()
                .over(
                    partition_by=node_id,
                    order_by=(
                        GraphEventSummaryModel.position.asc(),
                        GraphEventSummaryModel.event_id.asc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_created")
            .where(node_id.is_not(None))
            .where(role.is_not(None))
            .subquery()
        )
        first_roles = (
            select(roles_ranked.c.node_id, roles_ranked.c.role)
            .where(roles_ranked.c.row_number == 1)
            .subquery()
        )
        changed_state = func.json_extract(GraphEventSummaryModel.payload, "$.new_state")
        states_ranked = (
            select(
                node_id.label("node_id"),
                changed_state.label("state"),
                func.row_number()
                .over(
                    partition_by=node_id,
                    order_by=(
                        GraphEventSummaryModel.position.desc(),
                        GraphEventSummaryModel.event_id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_state_changed")
            .where(node_id.is_not(None))
            .subquery()
        )
        latest_states = (
            select(states_ranked.c.node_id, states_ranked.c.state)
            .where(states_ranked.c.row_number == 1)
            .subquery()
        )
        result = await self._session.execute(
            select(
                creations.c.node_id,
                func.coalesce(latest_states.c.state, creations.c.initial_state).label("state"),
                first_roles.c.role,
            )
            .select_from(creations)
            .outerjoin(first_roles, first_roles.c.node_id == creations.c.node_id)
            .outerjoin(latest_states, latest_states.c.node_id == creations.c.node_id)
            .order_by(creations.c.node_id)
            .limit(max_nodes)
        )
        return list(result)

    async def _digest_scheduler_blockers(self, run_id: str, *, limit: int) -> tuple[str, ...]:
        """Return a fixed window of deterministic scheduler blockers only."""
        node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        reason = func.json_extract(GraphEventSummaryModel.payload, "$.reason")
        ranked = (
            select(
                node_id.label("node_id"),
                reason.label("reason"),
                func.row_number()
                .over(partition_by=node_id, order_by=GraphEventSummaryModel.position.desc())
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_deferred")
            .subquery()
        )
        latest = (
            select(ranked.c.node_id, ranked.c.reason).where(ranked.c.row_number == 1).subquery()
        )
        creation_node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        creation_reason = func.json_extract(GraphEventSummaryModel.payload, "$.reason")
        creation_reasons_ranked = (
            select(
                creation_node_id.label("node_id"),
                creation_reason.label("reason"),
                func.row_number()
                .over(
                    partition_by=creation_node_id,
                    order_by=(
                        GraphEventSummaryModel.position.asc(),
                        GraphEventSummaryModel.event_id.asc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_created")
            .where(creation_node_id.is_not(None))
            .where(creation_reason.is_not(None))
            .subquery()
        )
        # Node-created facts may be repeated as valid enrichments.  Reduce to
        # one identity/reason row before the blocker join so the subsequent
        # node-level LIMIT is applied to unique nodes, not enrichments.
        creations = (
            select(creation_reasons_ranked.c.node_id, creation_reasons_ranked.c.reason)
            .where(creation_reasons_ranked.c.row_number == 1)
            .subquery()
        )
        state = GraphNodeDetailSummaryModel.state
        candidate = (state.in_(("planned", "blocked", "ready"))) & ~(
            (state == "ready") & (latest.c.reason == "max_grants_reached")
        )
        blocked = candidate & ((state == "blocked") | latest.c.reason.is_not(None))
        result = await self._session.execute(
            select(
                GraphNodeDetailSummaryModel.node_id,
                GraphNodeDetailSummaryModel.kind,
                latest.c.reason,
                creations.c.reason.label("creation_reason"),
            )
            .select_from(GraphNodeDetailSummaryModel)
            .outerjoin(latest, latest.c.node_id == GraphNodeDetailSummaryModel.node_id)
            .outerjoin(creations, creations.c.node_id == GraphNodeDetailSummaryModel.node_id)
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
            .where(blocked)
            .order_by(GraphNodeDetailSummaryModel.node_id)
            .limit(limit)
        )
        scheduler_blockers: list[str] = []
        review_blockers: list[str] = []
        for row in result:
            node = str(row.node_id)
            raw_reason = row.reason if isinstance(row.reason, str) else "blocked"
            bucket = (
                "waiting_resources"
                if raw_reason.startswith("resource_conflict")
                else "waiting_gates"
                if raw_reason.startswith("gate_not_approved")
                else "blocked"
            )
            scheduler_blockers.append(f"scheduler:{bucket}:{node}:{raw_reason}")
            if row.kind == "review" and isinstance(row.creation_reason, str):
                review_blockers.append(f"graph_review:{node}: {row.creation_reason}")
        # The public response has distinct scheduler/review categories encoded
        # in its string prefixes.  Each category has at most one entry per
        # node, and scheduler order (then review order) is deterministic.
        return tuple((*scheduler_blockers, *review_blockers))

    async def _latest_digest_deferred_reasons(
        self,
        run_id: str,
        node_ids: tuple[str, ...],
    ) -> dict[str, str]:
        if not node_ids:
            return {}
        node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        reason = func.json_extract(GraphEventSummaryModel.payload, "$.reason")
        ranked = (
            select(
                node_id.label("node_id"),
                reason.label("reason"),
                func.row_number()
                .over(partition_by=node_id, order_by=GraphEventSummaryModel.position.desc())
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_deferred")
            .where(node_id.in_(node_ids))
            .subquery()
        )
        result = await self._session.execute(
            select(ranked.c.node_id, ranked.c.reason).where(ranked.c.row_number == 1)
        )
        return {
            str(row.node_id): str(row.reason)
            for row in result
            if isinstance(row.node_id, str) and isinstance(row.reason, str)
        }

    async def _digest_scheduler_counts(self, run_id: str) -> tuple[int, int, int, int]:
        node_id = func.json_extract(GraphEventSummaryModel.payload, "$.node_id")
        reason = func.json_extract(GraphEventSummaryModel.payload, "$.reason")
        ranked = (
            select(
                node_id.label("node_id"),
                reason.label("reason"),
                func.row_number()
                .over(partition_by=node_id, order_by=GraphEventSummaryModel.position.desc())
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type == "node_deferred")
            .subquery()
        )
        latest = (
            select(ranked.c.node_id, ranked.c.reason).where(ranked.c.row_number == 1).subquery()
        )
        state = GraphNodeDetailSummaryModel.state
        scheduler_candidate = (state.in_(("planned", "blocked", "ready"))) & ~(
            (state == "ready") & (latest.c.reason == "max_grants_reached")
        )
        blocked = scheduler_candidate & ((state == "blocked") | latest.c.reason.is_not(None))
        waiting_resources = blocked & latest.c.reason.like("resource_conflict%")
        waiting_gates = blocked & latest.c.reason.like("gate_not_approved%")
        result = await self._session.execute(
            select(
                func.sum(case((state == "ready", 1), else_=0)),
                func.sum(case((blocked & ~waiting_resources & ~waiting_gates, 1), else_=0)),
                func.sum(case((waiting_resources, 1), else_=0)),
                func.sum(case((waiting_gates, 1), else_=0)),
            )
            .select_from(GraphNodeDetailSummaryModel)
            .outerjoin(latest, latest.c.node_id == GraphNodeDetailSummaryModel.node_id)
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
        )
        row = result.one()
        return (
            int(row[0] or 0),
            int(row[1] or 0),
            int(row[2] or 0),
            int(row[3] or 0),
        )

    async def _digest_lease_counts(self, run_id: str) -> tuple[int, int]:
        # These are exactly the lease lifecycle events reduced by
        # ``_reduce_lease``.  Terminal transitions must participate in the
        # window: filtering them out before ROW_NUMBER would resurrect an old
        # grant as the apparent current lease.
        lifecycle_event_types = frozenset(
            {
                "lease_granted",
                "lease_renewed",
                "lease_suspended",
                "lease_released",
                "lease_revoked",
                "lease_expired",
            }
        )
        lease_id = func.json_extract(GraphEventSummaryModel.payload, "$.lease_id")
        ranked = (
            select(
                GraphEventSummaryModel.event_type.label("event_type"),
                lease_id.label("lease_id"),
                func.row_number()
                .over(
                    partition_by=lease_id,
                    order_by=(
                        GraphEventSummaryModel.position.desc(),
                        GraphEventSummaryModel.event_id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(GraphEventSummaryModel.run_id == run_id)
            .where(GraphEventSummaryModel.event_type.in_(lifecycle_event_types))
            .where(lease_id.is_not(None))
            .subquery()
        )
        result = await self._session.execute(
            select(
                func.sum(
                    case((ranked.c.event_type.in_(("lease_granted", "lease_renewed")), 1), else_=0)
                ),
                func.sum(case((ranked.c.event_type == "lease_suspended", 1), else_=0)),
            ).where(ranked.c.row_number == 1)
        )
        row = result.one()
        return int(row[0] or 0), int(row[1] or 0)


__all__ = ["GraphHealthEvidenceReader", "HealthEvidenceReader"]


HealthEvidenceReader = GraphHealthEvidenceReader
