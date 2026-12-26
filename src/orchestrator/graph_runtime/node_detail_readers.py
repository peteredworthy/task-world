"""Bounded readers for the maintained graph node-detail read model."""

from __future__ import annotations

import json
from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import LargeBinary, case, cast as sql_cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    EventV2Model,
    GraphNodeDetailCollectionFactModel,
    GraphNodeDetailSummaryCheckpointModel,
    GraphNodeDetailSummaryModel,
)
from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader
from orchestrator.graph_runtime.store import (
    GRAPH_ARCHIVAL_ENTRY_BYTES,
    GRAPH_JSON_ARRAY_ITEMS,
    GRAPH_READ_CONTRACTS,
    GraphNodeDetailSummary,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)
from orchestrator.graph_runtime.maintained_writers import node_detail_summary_from_row


@dataclass(frozen=True, slots=True)
class NodeDetailCollectionPrefix:
    """A bounded collection prefix with its exact durable total."""

    items: tuple[dict[str, Any], ...]
    total_known: int
    selected_lease: dict[str, Any] | None = None


def _bounded_fact_payload(run_id: str, row: Any) -> dict[str, Any]:
    if int(row.actual_payload_bytes or 0) > GRAPH_ARCHIVAL_ENTRY_BYTES:
        raise GraphReadModelUnavailable(
            run_id,
            "node_detail",
            "collection_fact_exceeds_byte_cap",
        )
    return cast(dict[str, Any], json.loads(str(row.bounded_payload_json)))


class GraphNodeDetailReader:
    """Read maintained node-detail summaries through an injected session.

    This reader owns only bounded reads.  It does not receive a
    ``GraphEventStore``, repair stale rows, commit transactions, or expose the
    store's write-side collaborators.  Maintenance callers can use the typed
    collection result while refreshing a summary row in their existing
    transaction.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def current_position(self, run_id: str) -> int:
        return await GraphHealthEvidenceReader(self._session).require_current_history_position(
            run_id, owner="node_detail"
        )

    async def read_current_summary(
        self,
        run_id: str,
        node_id: str,
    ) -> GraphNodeDetailSummary | None:
        """Read one current summary without request-time repair or replay."""
        current = await self.current_position(run_id)
        if current == 0:
            return None
        checkpoint = await self._session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        if checkpoint is None or checkpoint.position != current:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["node_detail"].owner_read_model_name,
                "missing_or_stale",
                current_position=current,
            )
        row = await self._session.get(
            GraphNodeDetailSummaryModel,
            {"run_id": run_id, "node_id": node_id},
        )
        if row is None and await self._node_exists_in_authoritative_events(run_id, node_id):
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["node_detail"].owner_read_model_name,
                "missing_owner_row",
                current_position=current,
            )
        return node_detail_summary_from_row(row) if row is not None else None

    async def read_summary(
        self,
        run_id: str,
        node_id: str,
    ) -> GraphNodeDetailSummary | None:
        """Read one summary row without deciding whether maintenance is needed."""
        row = await self._session.get(
            GraphNodeDetailSummaryModel,
            {"run_id": run_id, "node_id": node_id},
        )
        return node_detail_summary_from_row(row) if row is not None else None

    async def read_collection_prefixes(
        self, run_id: str, collections: Mapping[str, Set[str]]
    ) -> dict[str, dict[str, NodeDetailCollectionPrefix]]:
        """Read exact counts and bounded JSON prefixes for some nodes' collections.

        SQL measures each selected payload before JSON decoding.  The reader
        therefore preserves the existing selected-row and decoded-byte caps,
        including the active-lease selection used by node-detail summaries.
        """
        fact = GraphNodeDetailCollectionFactModel
        partition = (fact.node_id, fact.collection_name)
        actual_bytes = func.length(sql_cast(fact.payload_json, LargeBinary))
        ranked = (
            select(
                fact.node_id,
                fact.collection_name,
                fact.item_key,
                actual_bytes.label("actual_payload_bytes"),
                case(
                    (actual_bytes <= GRAPH_ARCHIVAL_ENTRY_BYTES, fact.payload_json),
                    else_=None,
                ).label("bounded_payload_json"),
                func.count().over(partition_by=partition).label("total_known"),
                func.row_number()
                .over(partition_by=partition, order_by=fact.item_key)
                .label("item_rank"),
            )
            .where(fact.run_id == run_id)
            .where(fact.node_id.in_(sorted(collections)))
            .where(fact.collection_name.in_(sorted(set[str]().union(*collections.values()))))
            .subquery()
        )
        result = await self._session.execute(
            select(ranked)
            .where(ranked.c.item_rank <= GRAPH_JSON_ARRAY_ITEMS)
            .order_by(ranked.c.node_id, ranked.c.collection_name, ranked.c.item_key)
        )
        facts: dict[tuple[str, str], list[Any]] = {}
        for row in result:
            facts.setdefault((row.node_id, row.collection_name), []).append(row)

        prefixes: dict[str, dict[str, NodeDetailCollectionPrefix]] = {}
        for node_id, names in collections.items():
            prefixes[node_id] = {}
            for name in names:
                rows = facts.get((node_id, name), [])
                prefixes[node_id][name] = NodeDetailCollectionPrefix(
                    items=tuple(_bounded_fact_payload(run_id, row) for row in rows),
                    total_known=int(rows[0].total_known) if rows else 0,
                    selected_lease=(
                        await self._selected_lease(run_id, node_id) if name == "leases" else None
                    ),
                )
        return prefixes

    async def _selected_lease(self, run_id: str, node_id: str) -> dict[str, Any] | None:
        """Read the first active lease, or the first lease when none is active."""
        fact = GraphNodeDetailCollectionFactModel
        actual_bytes = func.length(sql_cast(fact.payload_json, LargeBinary))
        active_first = case(
            (func.json_extract(fact.payload_json, "$.state") == "active", 0), else_=1
        )
        result = await self._session.execute(
            select(
                actual_bytes.label("actual_payload_bytes"),
                case(
                    (actual_bytes <= GRAPH_ARCHIVAL_ENTRY_BYTES, fact.payload_json),
                    else_=None,
                ).label("bounded_payload_json"),
            )
            .where(fact.run_id == run_id, fact.node_id == node_id, fact.collection_name == "leases")
            .order_by(active_first, fact.item_key)
            .limit(1)
        )
        selected = result.one_or_none()
        return _bounded_fact_payload(run_id, selected) if selected is not None else None

    async def _node_exists_in_authoritative_events(self, run_id: str, node_id: str) -> bool:
        """Probe node creation without selecting or replaying event payloads."""
        position = await self._session.scalar(
            select(EventV2Model.version)
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type == "node_created")
            .where(func.json_extract(EventV2Model.payload, "$.payload.node_id") == node_id)
            .limit(1)
        )
        return position is not None


# Short name for callers that do not need the graph-specific qualifier.
NodeDetailReader = GraphNodeDetailReader


__all__ = [
    "GraphNodeDetailReader",
    "NodeDetailCollectionPrefix",
    "NodeDetailReader",
]
