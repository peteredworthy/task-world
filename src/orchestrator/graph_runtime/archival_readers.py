"""Bounded runtime readers for archival views and patch-attempt pages.

These readers own only bounded query families. They receive the caller's
session, never a ``GraphEventStore``, and never repair read models or commit.
"""

from __future__ import annotations

import json
from typing import Any, Literal, cast

from sqlalchemy import LargeBinary, case, cast as sql_cast, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    EventV2Model,
    GraphArchivalViewCheckpointModel,
    GraphFinalBlockerViewEntryModel,
    GraphRegionViewEntryModel,
    GraphTopologyViewEntryModel,
)
from orchestrator.graph_runtime.health_evidence_readers import GraphHealthEvidenceReader
from orchestrator.graph_runtime.store import (
    GRAPH_ARCHIVAL_ENTRY_BYTES,
    GRAPH_ARCHIVAL_PAGE_PAYLOAD_BYTES,
    GRAPH_EVENT_PAYLOAD_BYTES,
    GRAPH_READ_CONTRACTS,
    MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT,
    BoundedGraphPage,
    GraphExpectedPositionMismatch,
    GraphPatchAttemptPage,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)


def _json_utf8_byte_length(value: Any) -> Any:
    """Return the database UTF-8 byte length of a JSON text expression."""
    return func.length(sql_cast(value, LargeBinary))


class GraphArchivalReader:
    """Read bounded archival views and patch attempts through an injected session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def current_position(self, run_id: str) -> int:
        return await GraphHealthEvidenceReader(self._session).require_current_history_position(
            run_id, owner="archival"
        )

    async def read_graph_patch_attempt_page(
        self,
        run_id: str,
        *,
        after_position: int,
        limit: int,
    ) -> GraphPatchAttemptPage:
        """Read logical patch attempts without deserializing graph history."""
        if after_position < 0 or limit < 1:
            raise ValueError("after_position must be non-negative and limit must be positive")
        await self.current_position(run_id)
        aggregate_id = graph_aggregate_id(run_id)
        valid_payload = func.json_valid(EventV2Model.payload) == 1
        proposal_patch_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.value.patch_id")),
            else_=None,
        )
        direct_patch_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.patch_id")),
            else_=None,
        )
        proposal_rows = (
            select(
                proposal_patch_id.label("patch_id"),
                EventV2Model.version.label("position"),
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.event_type == "output_record_accepted")
            .where(valid_payload)
            .where(
                func.json_extract(EventV2Model.payload, "$.payload.record_type")
                == "graph_patch_proposal"
            )
            .where(proposal_patch_id.is_not(None))
        )
        outcome_types = (
            "graph_patch_accepted",
            "graph_patch_rejected",
            "graph_patch_superseded",
            "graph_patch_outcome",
        )
        outcome_rows = (
            select(
                direct_patch_id.label("patch_id"),
                EventV2Model.version.label("position"),
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.event_type.in_(outcome_types))
            .where(valid_payload)
            .where(direct_patch_id.is_not(None))
        )
        candidates = union_all(proposal_rows, outcome_rows).subquery()
        identities = (
            select(candidates.c.patch_id, func.min(candidates.c.position).label("position"))
            .group_by(candidates.c.patch_id)
            .having(func.min(candidates.c.position) > after_position)
            .order_by(func.min(candidates.c.position), candidates.c.patch_id)
            .limit(limit + 1)
        )
        identity_rows = list((await self._session.execute(identities)).mappings())
        has_more = len(identity_rows) > limit
        identity_rows = identity_rows[:limit]
        patch_ids = tuple(str(row["patch_id"]) for row in identity_rows)
        if not patch_ids:
            return GraphPatchAttemptPage((), {}, {}, False, 0, 0, False)

        # These are bounded by the identity page. Creation rows participate only
        # when their durable payload patch_id exactly matches; positional
        # adjacency would incorrectly attach an unrelated node to a patch.
        selected_patch_id = case(
            (EventV2Model.event_type == "output_record_accepted", proposal_patch_id),
            else_=direct_patch_id,
        )
        association_types = (
            "output_record_accepted",
            *outcome_types,
            "node_created",
            "edge_created",
        )
        facts_base = (
            select(
                EventV2Model.position.label("position"),
                selected_patch_id.label("patch_id"),
                func.row_number()
                .over(partition_by=selected_patch_id, order_by=EventV2Model.version)
                .label("row_number"),
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.event_type.in_(association_types))
            .where(valid_payload)
            .where(
                (EventV2Model.event_type != "output_record_accepted")
                | (
                    func.json_extract(EventV2Model.payload, "$.payload.record_type")
                    == "graph_patch_proposal"
                )
            )
            .where(selected_patch_id.in_(patch_ids))
            .subquery()
        )
        fact_payload_json = func.json_extract(EventV2Model.payload, "$.payload")
        fact_payload_size = _json_utf8_byte_length(fact_payload_json)
        facts_stmt = (
            select(
                EventV2Model.event_type,
                EventV2Model.version,
                func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
                case(
                    (fact_payload_size <= GRAPH_EVENT_PAYLOAD_BYTES, fact_payload_json),
                    else_=None,
                ).label("bounded_payload"),
            )
            .join(facts_base, EventV2Model.position == facts_base.c.position)
            .where(facts_base.c.row_number <= MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT + 1)
            .order_by(EventV2Model.version, EventV2Model.position)
        )
        facts_by_patch_id: dict[str, list[dict[str, Any]]] = {
            patch_id: [] for patch_id in patch_ids
        }
        partial = False
        for row in await self._session.execute(facts_stmt):
            if row.bounded_payload is None:
                partial = True
                continue
            try:
                typed_payload = cast(dict[str, Any], json.loads(str(row.bounded_payload)))
            except json.JSONDecodeError:
                partial = True
                continue
            value = typed_payload.get("value")
            patch_id = (
                cast(dict[str, Any], value).get("patch_id")
                if row.event_type == "output_record_accepted" and isinstance(value, dict)
                else typed_payload.get("patch_id")
            )
            if isinstance(patch_id, str) and patch_id in facts_by_patch_id:
                facts_by_patch_id[patch_id].append(
                    {
                        "event_id": row.event_id,
                        "event_type": row.event_type,
                        "position": row.version,
                        "payload": typed_payload,
                    }
                )
        # Historical accepted patches emitted uncorrelated creation events.
        # Every accepted attempt gets the legacy continuity window: an exact
        # same-patch creation keeps it open, while a foreign correlation closes
        # it. Exact rows are deduplicated below by durable event identity.
        legacy_creation_counts: dict[str, tuple[int, int]] = {}
        for patch_id, facts in facts_by_patch_id.items():
            accepted = next(
                (fact for fact in facts if fact["event_type"] == "graph_patch_accepted"), None
            )
            if accepted is None:
                continue
            fallback_facts, fallback_counts = await self._read_legacy_patch_creation_fallback(
                run_id,
                after_position=int(accepted["position"]),
                patch_id=patch_id,
            )
            if fallback_facts:
                facts.extend(fallback_facts)
            legacy_creation_counts[patch_id] = fallback_counts
        for patch_id, facts in facts_by_patch_id.items():
            unique: dict[str, dict[str, Any]] = {}
            for fact in facts:
                event_id = fact.get("event_id")
                identity = (
                    event_id
                    if isinstance(event_id, str)
                    else f"{fact['position']}:{fact['event_type']}"
                )
                unique.setdefault(identity, fact)
            facts_by_patch_id[patch_id] = sorted(
                unique.values(),
                key=lambda fact: (int(fact["position"]), str(fact.get("event_id", ""))),
            )
        # An outcome can legitimately predate/miss a proposal during recovery;
        # retain it but make the missing association explicit to callers.
        proposal_ids = {
            patch_id
            for patch_id, facts in facts_by_patch_id.items()
            if any(fact["event_type"] == "output_record_accepted" for fact in facts)
        }
        orphan_fact_count = sum(
            len(facts)
            for patch_id, facts in facts_by_patch_id.items()
            if patch_id not in proposal_ids
        )
        capped_fact_count = sum(
            max(0, len(facts) - MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT)
            for facts in facts_by_patch_id.values()
        )
        if capped_fact_count:
            for patch_id, facts in facts_by_patch_id.items():
                facts_by_patch_id[patch_id] = facts[:MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT]
        creation_counts_result = await self._session.execute(
            select(
                selected_patch_id.label("patch_id"),
                EventV2Model.event_type,
                func.count().label("count"),
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.event_type.in_(("node_created", "edge_created")))
            .where(valid_payload)
            .where(selected_patch_id.in_(patch_ids))
            .group_by(selected_patch_id, EventV2Model.event_type)
        )
        creation_counts: dict[str, list[int]] = {patch_id: [0, 0] for patch_id in patch_ids}
        for row in creation_counts_result.mappings():
            patch_id = row.get("patch_id")
            if isinstance(patch_id, str) and patch_id in creation_counts:
                index = 0 if row.get("event_type") == "node_created" else 1
                creation_counts[patch_id][index] = int(cast(int, row["count"]))
        for patch_id, counts in legacy_creation_counts.items():
            creation_counts[patch_id][0] += counts[0]
            creation_counts[patch_id][1] += counts[1]
        return GraphPatchAttemptPage(
            proposals=tuple(
                {"patch_id": str(row["patch_id"]), "position": int(row["position"])}
                for row in identity_rows
            ),
            facts_by_patch_id={
                patch_id: tuple(facts) for patch_id, facts in facts_by_patch_id.items()
            },
            creation_counts_by_patch_id={
                patch_id: (counts[0], counts[1]) for patch_id, counts in creation_counts.items()
            },
            has_more=has_more,
            orphan_fact_count=orphan_fact_count,
            capped_fact_count=capped_fact_count,
            partial=partial or orphan_fact_count > 0 or capped_fact_count > 0,
        )

    async def _read_legacy_patch_creation_fallback(
        self,
        run_id: str,
        *,
        after_position: int,
        patch_id: str,
    ) -> tuple[list[dict[str, Any]], tuple[int, int]]:
        """Read one legacy projector-compatible creation prefix in SQL."""
        aggregate_id = graph_aggregate_id(run_id)
        valid_payload = func.json_valid(EventV2Model.payload) == 1
        creation_type = EventV2Model.event_type.in_(("node_created", "edge_created"))
        payload_patch_id = case(
            (valid_payload, func.json_extract(EventV2Model.payload, "$.payload.patch_id")),
            else_=None,
        )
        is_legacy_creation = creation_type & valid_payload & payload_patch_id.is_(None)
        is_same_patch_creation = creation_type & valid_payload & (payload_patch_id == patch_id)
        is_contiguous_creation = is_legacy_creation | is_same_patch_creation
        prefix = (
            select(
                EventV2Model.position.label("position"),
                EventV2Model.event_type.label("event_type"),
                is_legacy_creation.label("is_legacy_creation"),
                func.sum(case((is_contiguous_creation, 0), else_=1))
                .over(order_by=EventV2Model.version)
                .label("boundary_count"),
            )
            .where(EventV2Model.aggregate_id == aggregate_id)
            .where(EventV2Model.version > after_position)
            .subquery()
        )
        count_result = await self._session.execute(
            select(prefix.c.event_type, func.count().label("count"))
            .where(prefix.c.boundary_count == 0)
            .where(prefix.c.is_legacy_creation)
            .group_by(prefix.c.event_type)
        )
        counts = {"node_created": 0, "edge_created": 0}
        for row in count_result.mappings():
            event_type = row.get("event_type")
            if event_type in counts:
                counts[cast(str, event_type)] = int(cast(int, row["count"]))
        payload_json = func.json_extract(EventV2Model.payload, "$.payload")
        payload_size = _json_utf8_byte_length(payload_json)
        result = await self._session.execute(
            select(
                EventV2Model.event_type,
                EventV2Model.version,
                func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
                case(
                    (payload_size <= GRAPH_EVENT_PAYLOAD_BYTES, payload_json),
                    else_=None,
                ).label("bounded_payload"),
            )
            .join(prefix, EventV2Model.position == prefix.c.position)
            .where(prefix.c.boundary_count == 0)
            .order_by(EventV2Model.version)
            .limit(MAX_GRAPH_PATCH_FACTS_PER_ATTEMPT + 1)
        )
        facts: list[dict[str, Any]] = []
        for row in result:
            if row.bounded_payload is None:
                continue
            try:
                payload = cast(dict[str, Any], json.loads(str(row.bounded_payload)))
            except json.JSONDecodeError:
                continue
            facts.append(
                {
                    "event_id": row.event_id,
                    "event_type": row.event_type,
                    "position": row.version,
                    "payload": payload,
                }
            )
        return facts, (counts["node_created"], counts["edge_created"])

    async def read_current_archival_view_page(
        self,
        run_id: str,
        view_name: Literal["topology", "final_blockers", "regions"],
        *,
        after_sequence: int,
        limit: int,
        expected_position: int | None = None,
    ) -> tuple[int, BoundedGraphPage[dict[str, Any]]] | None:
        """Read one exact, keyset-paginated archival view without replaying events."""
        current = await self.current_position(run_id)
        if expected_position is not None and expected_position != current:
            raise GraphExpectedPositionMismatch(run_id, expected_position, current)
        if current == 0:
            return None
        checkpoint = await self._session.get(GraphArchivalViewCheckpointModel, run_id)
        owner = GRAPH_READ_CONTRACTS[view_name].owner_read_model_name
        if (
            checkpoint is None
            or checkpoint.position != current
            or checkpoint.target_position is not None
        ):
            raise GraphReadModelUnavailable(
                run_id,
                owner,
                "missing_or_stale",
                current_position=current,
            )

        async def page_rows(model: Any) -> tuple[list[Any], bool]:
            """Select a byte-fitting keyset page before JSON ORM decoding."""
            payload_size = _json_utf8_byte_length(model.payload)
            candidate_result = await self._session.execute(
                select(model.sequence, payload_size.label("payload_size"))
                .where(model.run_id == run_id)
                .where(model.sequence > after_sequence)
                .order_by(model.sequence)
                .limit(limit + 1)
            )
            selected_sequences: list[int] = []
            used_bytes = 0
            candidates = list(candidate_result)
            for candidate in candidates[:limit]:
                size = int(candidate.payload_size or 0)
                if size > GRAPH_ARCHIVAL_ENTRY_BYTES:
                    raise GraphReadModelUnavailable(
                        run_id,
                        owner,
                        "entry_exceeds_byte_cap",
                        current_position=current,
                    )
                contribution = size + 128
                if (
                    selected_sequences
                    and used_bytes + contribution > GRAPH_ARCHIVAL_PAGE_PAYLOAD_BYTES
                ):
                    break
                if not selected_sequences and contribution > GRAPH_ARCHIVAL_PAGE_PAYLOAD_BYTES:
                    raise GraphReadModelUnavailable(
                        run_id,
                        owner,
                        "entry_exceeds_page_byte_cap",
                        current_position=current,
                    )
                selected_sequences.append(int(candidate.sequence))
                used_bytes += contribution
            if not selected_sequences:
                return [], bool(candidates)
            decoded_result = await self._session.execute(
                select(model)
                .where(model.run_id == run_id)
                .where(model.sequence.in_(selected_sequences))
                .order_by(model.sequence)
            )
            has_more = len(selected_sequences) < len(candidates)
            return list(decoded_result.scalars()), has_more

        if view_name == "topology":
            total_known = int(
                await self._session.scalar(
                    select(func.count())
                    .select_from(GraphTopologyViewEntryModel)
                    .where(GraphTopologyViewEntryModel.run_id == run_id)
                )
                or 0
            )
            rows, has_more = await page_rows(GraphTopologyViewEntryModel)
            items = [{**dict(row.payload), "_entry_kind": row.entry_kind} for row in rows]
        elif view_name == "final_blockers":
            total_known = int(
                await self._session.scalar(
                    select(func.count())
                    .select_from(GraphFinalBlockerViewEntryModel)
                    .where(GraphFinalBlockerViewEntryModel.run_id == run_id)
                )
                or 0
            )
            rows, has_more = await page_rows(GraphFinalBlockerViewEntryModel)
            items = [dict(row.payload) for row in rows]
        else:
            total_known = int(
                await self._session.scalar(
                    select(func.count())
                    .select_from(GraphRegionViewEntryModel)
                    .where(GraphRegionViewEntryModel.run_id == run_id)
                )
                or 0
            )
            rows, has_more = await page_rows(GraphRegionViewEntryModel)
            items = [dict(row.payload) for row in rows]
        next_cursor = rows[-1].sequence if rows and has_more else None
        return checkpoint.position, BoundedGraphPage(
            items=tuple(items),
            truncated=next_cursor is not None,
            total_known=total_known,
            next_cursor=next_cursor,
        )


ArchivalReader = GraphArchivalReader


__all__ = ["ArchivalReader", "GraphArchivalReader"]
