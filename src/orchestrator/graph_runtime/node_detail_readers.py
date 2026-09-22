"""Bounded readers for the maintained graph node-detail read model."""

from __future__ import annotations

import json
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
        result = await self._session.execute(
            select(func.max(EventV2Model.version)).where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id)
            )
        )
        return int(result.scalar_one_or_none() or 0)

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

    async def read_collection_prefix(
        self,
        run_id: str,
        node_id: str,
        collection_name: str,
    ) -> NodeDetailCollectionPrefix:
        """Read one collection's exact count and bounded JSON prefix.

        SQL measures each selected payload before JSON decoding.  The reader
        therefore preserves the existing selected-row and decoded-byte caps,
        including the active-lease selection used by node-detail summaries.
        """
        where = (
            GraphNodeDetailCollectionFactModel.run_id == run_id,
            GraphNodeDetailCollectionFactModel.node_id == node_id,
            GraphNodeDetailCollectionFactModel.collection_name == collection_name,
        )
        actual_bytes = func.length(
            sql_cast(GraphNodeDetailCollectionFactModel.payload_json, LargeBinary)
        )
        prefix_result = await self._session.execute(
            select(
                GraphNodeDetailCollectionFactModel.item_key,
                actual_bytes.label("actual_payload_bytes"),
                case(
                    (
                        actual_bytes <= GRAPH_ARCHIVAL_ENTRY_BYTES,
                        GraphNodeDetailCollectionFactModel.payload_json,
                    ),
                    else_=None,
                ).label("bounded_payload_json"),
                func.count().over().label("total_known"),
            )
            .where(*where)
            .order_by(GraphNodeDetailCollectionFactModel.item_key)
            .limit(GRAPH_JSON_ARRAY_ITEMS)
        )
        prefix = list(prefix_result)
        if any(int(fact.actual_payload_bytes or 0) > GRAPH_ARCHIVAL_ENTRY_BYTES for fact in prefix):
            raise GraphReadModelUnavailable(
                run_id,
                "node_detail",
                "collection_fact_exceeds_byte_cap",
            )
        total_known = int(prefix[0].total_known) if prefix else 0
        retained = tuple(
            cast(dict[str, Any], json.loads(str(fact.bounded_payload_json))) for fact in prefix
        )

        selected_lease: dict[str, Any] | None = None
        if collection_name == "leases":
            active_first = case(
                (
                    func.json_extract(
                        GraphNodeDetailCollectionFactModel.payload_json,
                        "$.state",
                    )
                    == "active",
                    0,
                ),
                else_=1,
            )
            selected_result = await self._session.execute(
                select(
                    GraphNodeDetailCollectionFactModel.item_key,
                    actual_bytes.label("actual_payload_bytes"),
                    case(
                        (
                            actual_bytes <= GRAPH_ARCHIVAL_ENTRY_BYTES,
                            GraphNodeDetailCollectionFactModel.payload_json,
                        ),
                        else_=None,
                    ).label("bounded_payload_json"),
                )
                .where(*where)
                .order_by(active_first, GraphNodeDetailCollectionFactModel.item_key)
                .limit(1)
            )
            selected = selected_result.one_or_none()
            if selected is not None:
                if int(selected.actual_payload_bytes or 0) > GRAPH_ARCHIVAL_ENTRY_BYTES:
                    raise GraphReadModelUnavailable(
                        run_id,
                        "node_detail",
                        "collection_fact_exceeds_byte_cap",
                    )
                selected_lease = cast(
                    dict[str, Any],
                    json.loads(str(selected.bounded_payload_json)),
                )
        return NodeDetailCollectionPrefix(retained, total_known, selected_lease)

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
