"""Bounded runtime readers for file-state and artifact authorization facts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import LargeBinary, and_, case, cast as sql_cast, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model, GraphArtifactReferenceModel, RunModel
from orchestrator.graph import Actor, ActorKind, EventEnvelope, MAX_EVENT_ENVELOPE_BYTES
from orchestrator.graph_runtime.store import (
    FILE_STATE_BOUNDARY_EVENT_TYPES,
    FILE_STATE_GATEKEEPER_FACT_EVENT_TYPES,
    GRAPH_READ_CONTRACTS,
    MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY,
    FileStateReportPage,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)

_RUNNER_CACHE_CARRIER_EVENT_TYPES = frozenset(
    {
        "runner_baseline_recorded",
        "runner_submission_staged",
        "runner_completion_witnessed",
        "runner_boundary_mismatch",
        "runner_recovery_requested",
        "runner_execution_finalized",
    }
)
_RUNNER_CACHE_CARRIER_PATHS = (
    "$.payload.cache_roots",
    "$.payload.observed_cache_roots",
    "$.payload.authorized_cache_roots",
    "$.payload.legacy_cache_root_paths",
)


@dataclass(frozen=True, slots=True)
class AuthorizedArtifactReference:
    """One durable, run-scoped artifact authorization fact."""

    artifact_id: str
    content_hash: str
    size_bytes: int
    media_type: str
    encoding: str | None
    storage_uri: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "content_hash": self.content_hash,
            "size_bytes": self.size_bytes,
            "media_type": self.media_type,
            "encoding": self.encoding,
            "storage_uri": self.storage_uri,
        }


def _json_utf8_byte_length(value: Any) -> Any:
    """Return the database UTF-8 byte length of a JSON text expression."""
    return func.length(sql_cast(value, LargeBinary))


def _compatibility_compacted_event_json() -> Any:
    """Build the SQL-only compacted envelope used by bounded legacy reads."""
    runner_compacted = func.json_remove(EventV2Model.payload, *_RUNNER_CACHE_CARRIER_PATHS)
    cache_authority_hash_type = func.json_type(
        EventV2Model.payload, "$.payload.cache_authority_hash"
    )
    cache_status_evidence_type = func.json_type(
        EventV2Model.payload, "$.payload.cache_status_evidence"
    )
    legacy_cache_root_paths_type = func.json_type(
        EventV2Model.payload, "$.payload.legacy_cache_root_paths"
    )
    legacy_cache_root_paths_length = func.json_array_length(
        EventV2Model.payload, "$.payload.legacy_cache_root_paths"
    )
    runner_cache_carriers_are_redundant = and_(
        cache_authority_hash_type == "text",
        cache_status_evidence_type == "array",
        or_(
            legacy_cache_root_paths_type.is_(None),
            legacy_cache_root_paths_type == "null",
            and_(
                legacy_cache_root_paths_type == "array",
                legacy_cache_root_paths_length == 0,
            ),
        ),
    )
    outer_paths = func.json_each(
        func.coalesce(func.json_extract(EventV2Model.payload, "$.payload.paths"), "[]")
    ).table_valued("key", "value")
    non_cache_outer_paths = (
        select(func.coalesce(func.json_group_array(func.json(outer_paths.c.value)), "[]"))
        .select_from(outer_paths)
        .where(
            or_(
                func.json_extract(outer_paths.c.value, "$.classification").is_(None),
                func.json_extract(outer_paths.c.value, "$.classification") != "tool_cache",
            )
        )
        .correlate(EventV2Model)
        .scalar_subquery()
    )
    outer_file_state_compacted = func.json_set(
        EventV2Model.payload,
        "$.payload.paths",
        func.json(non_cache_outer_paths),
    )
    nested_paths_type = func.json_type(EventV2Model.payload, "$.payload.payload.paths")
    nested_paths = func.json_each(
        func.coalesce(func.json_extract(EventV2Model.payload, "$.payload.payload.paths"), "[]")
    ).table_valued("key", "value")
    non_cache_nested_paths = (
        select(func.coalesce(func.json_group_array(func.json(nested_paths.c.value)), "[]"))
        .select_from(nested_paths)
        .where(
            or_(
                func.json_extract(nested_paths.c.value, "$.classification").is_(None),
                func.json_extract(nested_paths.c.value, "$.classification") != "tool_cache",
            )
        )
        .correlate(EventV2Model)
        .scalar_subquery()
    )
    file_state_compacted = case(
        (
            nested_paths_type == "array",
            func.json_set(
                outer_file_state_compacted,
                "$.payload.payload.paths",
                func.json(non_cache_nested_paths),
            ),
        ),
        else_=outer_file_state_compacted,
    )
    return case(
        (
            and_(
                EventV2Model.event_type.in_(_RUNNER_CACHE_CARRIER_EVENT_TYPES),
                runner_cache_carriers_are_redundant,
            ),
            runner_compacted,
        ),
        (EventV2Model.event_type == "file_state_accepted", file_state_compacted),
        else_=EventV2Model.payload,
    )


class GraphArtifactReferenceReader:
    """Read durable artifact authorization facts through an injected session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def artifact_content_hash_is_referenced(
        self,
        content_hash: str,
        *,
        repo_name: str,
        excluding_run_id: str,
    ) -> bool:
        """Probe one project-scoped artifact mark without loading survivor IDs."""
        referenced = await self._session.scalar(
            select(GraphArtifactReferenceModel.content_hash)
            .join(RunModel, RunModel.id == GraphArtifactReferenceModel.run_id)
            .where(GraphArtifactReferenceModel.content_hash == content_hash)
            .where(GraphArtifactReferenceModel.run_id != excluding_run_id)
            .where(RunModel.repo_name == repo_name)
            .limit(1)
        )
        if referenced is not None:
            return True
        # Private runner receipts must survive another run's collection.
        # Their hashes never grant access through the public artifact index.
        private = await self._session.scalar(
            select(EventV2Model.position)
            .join(RunModel, RunModel.id == EventV2Model.aggregate_id)
            .where(
                EventV2Model.event_type == "graph_runner_evidence_observed",
                EventV2Model.aggregate_id != excluding_run_id,
                RunModel.repo_name == repo_name,
                or_(
                    func.json_extract(EventV2Model.payload, "$.artifact.content_hash")
                    == content_hash,
                    func.json_extract(EventV2Model.payload, "$.companion.content_hash")
                    == content_hash,
                ),
            )
            .limit(1)
        )
        return private is not None

    async def read_authorized_artifact_reference(
        self,
        run_id: str,
        content_hash: str,
    ) -> AuthorizedArtifactReference | None:
        """Read one run-scoped artifact authorization fact."""
        row = await self._session.get(GraphArtifactReferenceModel, (run_id, content_hash))
        if row is None:
            return None
        return AuthorizedArtifactReference(
            artifact_id=row.artifact_id,
            content_hash=row.content_hash,
            size_bytes=row.size_bytes,
            media_type=row.media_type,
            encoding=row.encoding,
            storage_uri=row.storage_uri,
        )


class GraphFileStateReader:
    """Read bounded file-state boundaries and their gatekeeper facts."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def read_file_state_report_page(
        self,
        run_id: str,
        *,
        from_position: int,
        limit: int,
        path_limit: int,
    ) -> FileStateReportPage:
        """Read complete, bounded logical file-state boundary groups."""
        payload_cap = min(
            GRAPH_READ_CONTRACTS["file_state"].byte_cap,
            MAX_EVENT_ENVELOPE_BYTES,
        )
        compacted_payload = _compatibility_compacted_event_json()
        payload_size = _json_utf8_byte_length(compacted_payload)
        result = await self._session.execute(
            select(
                EventV2Model.version,
                EventV2Model.event_type,
                EventV2Model.timestamp,
                func.json_extract(EventV2Model.payload, "$.event_id").label("event_id"),
                func.json_extract(EventV2Model.payload, "$.causation_id").label("causation_id"),
                func.json_extract(EventV2Model.payload, "$.correlation_id").label("correlation_id"),
                func.json_extract(EventV2Model.payload, "$.payload.record_id").label("record_id"),
                func.json_extract(EventV2Model.payload, "$.payload.record_kind").label(
                    "record_kind"
                ),
                func.json_extract(EventV2Model.payload, "$.payload.producer_node_id").label(
                    "producer_node_id"
                ),
                func.json_extract(EventV2Model.payload, "$.payload.snapshot_id").label(
                    "snapshot_id"
                ),
                func.json_extract(EventV2Model.payload, "$.payload.verdict").label("verdict"),
                func.json_extract(
                    EventV2Model.payload, "$.payload.paths_manifest_ref.manifest_hash"
                ).label("paths_manifest_hash"),
                case(
                    (payload_size <= payload_cap, compacted_payload),
                    else_=None,
                ).label("bounded_payload"),
            )
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type.in_(FILE_STATE_BOUNDARY_EVENT_TYPES))
            .where(EventV2Model.version >= from_position)
            .order_by(EventV2Model.version)
            .limit(limit + 1)
        )
        boundaries = tuple(
            [
                await self._decode_file_state_boundary(run_id, row, path_limit=path_limit)
                for row in result
            ]
        )
        selected_boundaries = boundaries[:limit]
        record_ids = tuple(
            record_id
            for event in selected_boundaries
            if event.event_type == "file_state_accepted"
            and isinstance((record_id := event.payload.get("record_id")), str)
        )
        facts, fact_counts = await self._read_file_state_gatekeeper_facts(run_id, record_ids)
        orphan_count = await self._count_orphan_file_state_gatekeeper_facts(run_id)
        return FileStateReportPage(
            boundaries=selected_boundaries,
            has_more=len(boundaries) > limit,
            associated_facts=facts,
            associated_fact_counts=fact_counts,
            orphan_gatekeeper_fact_count=orphan_count,
        )

    async def _decode_file_state_boundary(
        self,
        run_id: str,
        row: Any,
        *,
        path_limit: int,
    ) -> EventEnvelope:
        manifest_hash = row.paths_manifest_hash
        if row.bounded_payload is not None and isinstance(manifest_hash, str):
            return await self._decode_referenced_file_state_boundary(
                run_id, row, manifest_hash=manifest_hash, path_limit=path_limit
            )
        if row.bounded_payload is not None:
            return self._decode_selected_bounded_event(run_id, row)
        if row.event_type != "file_state_accepted":
            return self._decode_selected_bounded_event(run_id, row)
        record_id = row.record_id
        snapshot_id = row.snapshot_id
        if not isinstance(record_id, str) or not isinstance(snapshot_id, str):
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["file_state"].owner_read_model_name,
                "oversized_boundary_missing_identity",
                current_position=int(row.version),
            )
        (
            path_entries,
            source_total,
            classification_counts,
        ) = await self._read_bounded_file_state_paths(
            run_id,
            position=int(row.version),
            path_limit=path_limit,
        )
        payload: dict[str, Any] = {
            "record_id": record_id,
            "record_kind": row.record_kind,
            "producer_node_id": row.producer_node_id,
            "snapshot_id": snapshot_id,
            "verdict": row.verdict,
            "classifications": path_entries,
            "_captured_source_entries_total": source_total,
            "_classification_counts": classification_counts,
        }
        return EventEnvelope(
            event_id=str(row.event_id or f"graph-event-{row.version}"),
            run_id=run_id,
            position=int(row.version),
            event_type="file_state_accepted",
            schema_version=1,
            actor=Actor(kind=ActorKind.CONTROLLER),
            timestamp=row.timestamp,
            causation_id=str(row.causation_id) if row.causation_id is not None else None,
            correlation_id=str(row.correlation_id) if row.correlation_id is not None else None,
            payload=payload,
        )

    async def _decode_referenced_file_state_boundary(
        self,
        run_id: str,
        row: Any,
        *,
        manifest_hash: str,
        path_limit: int,
    ) -> EventEnvelope:
        """Decode a record whose inventory lives in `file_state_paths_recorded` chunks."""
        decoded = self._decode_selected_bounded_event(run_id, row)
        path_entries, source_total, classification_counts = await self._read_bounded_chunk_paths(
            run_id, manifest_hash=manifest_hash, path_limit=path_limit
        )
        payload = {
            key: value
            for key, value in decoded.payload.items()
            if key not in {"paths", "paths_manifest_ref"}
        }
        payload["classifications"] = path_entries
        payload["_captured_source_entries_total"] = source_total
        payload["_classification_counts"] = classification_counts
        return decoded.model_copy(update={"payload": payload})

    async def _read_bounded_chunk_paths(
        self,
        run_id: str,
        *,
        manifest_hash: str,
        path_limit: int,
    ) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
        chunk_entries = (
            func.json_each(EventV2Model.payload, "$.payload.entries")
            .table_valued("key", "value")
            .alias("file_state_chunk_entries")
        )
        classification = func.json_extract(chunk_entries.c.value, "$.classification")
        non_cache_entry = or_(classification.is_(None), classification != "tool_cache")
        chunk_scope = and_(
            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
            EventV2Model.event_type == "file_state_paths_recorded",
            func.json_extract(EventV2Model.payload, "$.payload.manifest_hash") == manifest_hash,
        )
        source_total = 0
        classification_counts: dict[str, int] = {}
        count_rows = await self._session.execute(
            select(func.count().label("entry_count"), classification.label("classification"))
            .select_from(EventV2Model)
            .join(chunk_entries, true())
            .where(chunk_scope)
            .where(non_cache_entry)
            .group_by(classification)
        )
        for count_row in count_rows:
            count = int(count_row.entry_count)
            source_total += count
            if isinstance(count_row.classification, str):
                name = str(count_row.classification)
                classification_counts[name] = classification_counts.get(name, 0) + count
        entry_rows = await self._session.execute(
            select(chunk_entries.c.value)
            .select_from(EventV2Model)
            .join(chunk_entries, true())
            .where(chunk_scope)
            .where(non_cache_entry)
            .order_by(EventV2Model.version, chunk_entries.c.key)
            .limit(path_limit)
        )
        entries: list[dict[str, Any]] = []
        for entry_row in entry_rows:
            raw_entry = entry_row[0]
            if not isinstance(raw_entry, str):
                continue
            try:
                decoded = json.loads(raw_entry)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                entries.append(cast(dict[str, Any], decoded))
        return entries, source_total, classification_counts

    async def _read_bounded_file_state_paths(
        self,
        run_id: str,
        *,
        position: int,
        path_limit: int,
    ) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
        source_keys = (
            "paths",
            "classifications",
            "residue",
            "tracked",
            "untracked",
            "ignored",
            "external",
        )
        entries: list[dict[str, Any]] = []
        source_total = 0
        classification_counts: dict[str, int] = {}
        for source_key in source_keys:
            array_entries = (
                func.json_each(EventV2Model.payload, f"$.payload.{source_key}")
                .table_valued("key", "value")
                .alias(f"file_state_{source_key}")
            )
            classification = func.json_extract(array_entries.c.value, "$.classification")
            non_cache_entry = or_(classification.is_(None), classification != "tool_cache")
            count_rows = await self._session.execute(
                select(
                    func.count().label("entry_count"),
                    classification.label("classification"),
                )
                .select_from(EventV2Model)
                .join(array_entries, true())
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                .where(EventV2Model.version == position)
                .where(non_cache_entry)
                .group_by(classification)
            )
            for count_row in count_rows:
                count = int(count_row.entry_count)
                source_total += count
                if isinstance(count_row.classification, str):
                    classification_name = str(count_row.classification)
                    classification_counts[classification_name] = (
                        classification_counts.get(classification_name, 0) + count
                    )
            if len(entries) >= path_limit:
                continue
            entry_rows = await self._session.execute(
                select(array_entries.c.value)
                .select_from(EventV2Model)
                .join(array_entries, true())
                .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
                .where(EventV2Model.version == position)
                .where(non_cache_entry)
                .order_by(array_entries.c.key)
                .limit(path_limit - len(entries))
            )
            for entry_row in entry_rows:
                raw_entry = entry_row[0]
                if not isinstance(raw_entry, str):
                    continue
                try:
                    decoded = json.loads(raw_entry)
                except json.JSONDecodeError:
                    continue
                if isinstance(decoded, dict):
                    entries.append(cast(dict[str, Any], decoded))
        return entries, source_total, classification_counts

    async def _read_file_state_gatekeeper_facts(
        self,
        run_id: str,
        record_ids: tuple[str, ...],
    ) -> tuple[tuple[EventEnvelope, ...], dict[str, int]]:
        if not record_ids:
            return (), {}
        payload_cap = min(
            GRAPH_READ_CONTRACTS["file_state"].byte_cap,
            MAX_EVENT_ENVELOPE_BYTES,
        )
        record_id_expr = func.json_extract(EventV2Model.payload, "$.payload.file_state_record_id")
        fact_count_result = await self._session.execute(
            select(record_id_expr.label("record_id"), func.count().label("fact_count"))
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type.in_(FILE_STATE_GATEKEEPER_FACT_EVENT_TYPES))
            .where(record_id_expr.in_(record_ids))
            .group_by(record_id_expr)
        )
        fact_counts = {
            str(row.record_id): int(row.fact_count)
            for row in fact_count_result
            if isinstance(row.record_id, str)
        }
        row_number = (
            func.row_number()
            .over(partition_by=record_id_expr, order_by=EventV2Model.version)
            .label("row_number")
        )
        ranked = (
            select(EventV2Model.position.label("position"), row_number)
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type.in_(FILE_STATE_GATEKEEPER_FACT_EVENT_TYPES))
            .where(record_id_expr.in_(record_ids))
            .subquery()
        )
        compacted_payload = _compatibility_compacted_event_json()
        payload_size = _json_utf8_byte_length(compacted_payload)
        fact_result = await self._session.execute(
            select(
                EventV2Model.version,
                case(
                    (payload_size <= payload_cap, compacted_payload),
                    else_=None,
                ).label("bounded_payload"),
            )
            .join(ranked, EventV2Model.position == ranked.c.position)
            .where(ranked.c.row_number <= MAX_FILE_STATE_GATEKEEPER_FACTS_PER_BOUNDARY)
            .order_by(EventV2Model.version)
        )
        return (
            tuple(self._decode_selected_bounded_event(run_id, row) for row in fact_result),
            fact_counts,
        )

    @staticmethod
    def _decode_selected_bounded_event(run_id: str, row: Any) -> EventEnvelope:
        if row.bounded_payload is None:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["file_state"].owner_read_model_name,
                "event_payload_exceeds_byte_cap",
                current_position=int(row.version),
            )
        try:
            return EventEnvelope.model_validate(json.loads(str(row.bounded_payload)))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise GraphReadModelUnavailable(
                run_id,
                GRAPH_READ_CONTRACTS["file_state"].owner_read_model_name,
                "malformed_event_payload",
                current_position=int(row.version),
            ) from exc

    async def _count_orphan_file_state_gatekeeper_facts(self, run_id: str) -> int:
        fact_record_id = func.json_extract(EventV2Model.payload, "$.payload.file_state_record_id")
        accepted = EventV2Model.__table__.alias("file_state_accepted")
        matching_boundary = (
            select(1)
            .select_from(accepted)
            .where(accepted.c.aggregate_id == graph_aggregate_id(run_id))
            .where(accepted.c.event_type == "file_state_accepted")
            .where(func.json_extract(accepted.c.payload, "$.payload.record_id") == fact_record_id)
            .exists()
        )
        result = await self._session.execute(
            select(func.count())
            .select_from(EventV2Model)
            .where(EventV2Model.aggregate_id == graph_aggregate_id(run_id))
            .where(EventV2Model.event_type.in_(FILE_STATE_GATEKEEPER_FACT_EVENT_TYPES))
            .where(~matching_boundary)
        )
        return int(result.scalar_one())


FileStateReader = GraphFileStateReader
ArtifactReferenceReader = GraphArtifactReferenceReader

__all__ = [
    "ArtifactReferenceReader",
    "AuthorizedArtifactReference",
    "FileStateReader",
    "GraphArtifactReferenceReader",
    "GraphFileStateReader",
]
