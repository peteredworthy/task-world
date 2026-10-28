"""Atomic recovery of current graph-only SQL outbox journals."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db.access.jsonl_outbox import discover_journal_segments
from orchestrator.db.format import (
    UnsupportedPersistenceFormatError,
    validate_journal_record,
    validate_stored_event,
)
from orchestrator.db.orm.models import EventV2Model
from orchestrator.db.projections import ProjectionRegistry
from orchestrator.workflow import WorkflowEvent

logger = logging.getLogger(__name__)


def _record_batches(
    path: Path, batch_size: int = 64, batch_bytes_limit: int = 1024 * 1024
) -> Generator[list[dict[str, Any]], None, None]:
    """Read bounded batches; malformed input is a refusal, never skipped data."""
    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    try:
        with path.open("rb") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                if batch and batch_bytes + len(line) > batch_bytes_limit:
                    yield batch
                    batch = []
                    batch_bytes = 0
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise UnsupportedPersistenceFormatError(
                        f"Invalid journal format in {path}:{line_number}"
                    ) from exc
                if not isinstance(record, dict):
                    raise UnsupportedPersistenceFormatError(
                        f"Invalid journal record in {path}:{line_number}: expected object"
                    )
                batch.append(cast(dict[str, Any], record))
                batch_bytes += len(line)
                if len(batch) == batch_size or batch_bytes >= batch_bytes_limit:
                    yield batch
                    batch = []
                    batch_bytes = 0
            if batch:
                yield batch
    except OSError as exc:
        raise UnsupportedPersistenceFormatError(f"Cannot read journal {path}: {exc}") from exc


async def _journal_batches(path: Path) -> AsyncIterator[list[dict[str, Any]]]:
    batches = _record_batches(path)
    try:
        while (batch := await asyncio.to_thread(next, batches, None)) is not None:
            yield batch
    finally:
        await asyncio.to_thread(batches.close)


async def bootstrap_from_jsonl(
    session: AsyncSession,
    journal_path: Path | str | None,
    projection_registry: ProjectionRegistry,
    *,
    validate_only: bool = False,
) -> None:
    """Validate every segment, then atomically recover an empty operational store.

    Existing SQL state is authoritative, but its recovery inputs are still
    checked so unsupported history cannot silently wait for the next reset.
    Staging is disposable and bounded; no operational row is written until the
    entire journal is validated. A savepoint rolls back projection failures even
    if the caller catches the refusal and commits its surrounding transaction.
    """
    if journal_path is None:
        logger.warning("bootstrap_from_jsonl: journal_path is None, skipping bootstrap")
        return
    path = Path(journal_path)
    paths = [segment.path for segment in discover_journal_segments(path)]
    if path.exists():
        paths.append(path)
    if not paths:
        logger.warning("bootstrap_from_jsonl: journal file %s not found, skipping bootstrap", path)
        return

    await session.execute(
        text(
            "CREATE TEMP TABLE bootstrap_journal_records ("
            "position INTEGER NOT NULL, aggregate_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "timestamp TEXT NOT NULL, payload TEXT NOT NULL)"
        )
    )
    try:
        for segment_path in paths:
            async for batch in _journal_batches(segment_path):
                values: list[dict[str, Any]] = []
                for record in batch:
                    parsed = validate_journal_record(record)
                    values.append(
                        {
                            "position": parsed.position,
                            "aggregate_id": parsed.aggregate_id,
                            "event_type": parsed.event_type,
                            "timestamp": parsed.timestamp,
                            "payload": json.dumps(parsed.payload, sort_keys=True),
                        }
                    )
                await session.execute(
                    text(
                        "INSERT INTO bootstrap_journal_records "
                        "(position, aggregate_id, event_type, timestamp, payload) "
                        "VALUES (:position, :aggregate_id, :event_type, :timestamp, :payload)"
                    ),
                    values,
                )
        conflict = await session.scalar(
            text(
                "SELECT position FROM bootstrap_journal_records GROUP BY position "
                "HAVING COUNT(DISTINCT json_array(aggregate_id, event_type, timestamp, payload)) > 1 LIMIT 1"
            )
        )
        if conflict is not None:
            raise UnsupportedPersistenceFormatError(
                f"Conflicting journal records at position {conflict}"
            )
        duplicate_creation = await session.scalar(
            text(
                "SELECT aggregate_id FROM bootstrap_journal_records WHERE event_type='run_created' "
                "AND aggregate_id NOT LIKE 'graph:%' GROUP BY aggregate_id "
                "HAVING COUNT(DISTINCT position) > 1 LIMIT 1"
            )
        )
        if duplicate_creation is not None:
            raise UnsupportedPersistenceFormatError(
                f"Duplicate run creation for {duplicate_creation}"
            )
        incomplete_graph = await session.scalar(
            text(
                "SELECT aggregate_id FROM bootstrap_journal_records WHERE aggregate_id LIKE 'graph:%' "
                "GROUP BY aggregate_id HAVING MIN(json_extract(payload, '$.position')) != 1 "
                "OR MAX(json_extract(payload, '$.position')) != COUNT(DISTINCT position) "
                "OR COUNT(DISTINCT json_extract(payload, '$.position')) != COUNT(DISTINCT position) LIMIT 1"
            )
        )
        if incomplete_graph is not None:
            raise UnsupportedPersistenceFormatError(
                f"Invalid incomplete graph journal stream {incomplete_graph}"
            )
        missing_metadata = await session.scalar(
            text(
                "SELECT graph.aggregate_id FROM bootstrap_journal_records AS graph "
                "WHERE graph.aggregate_id LIKE 'graph:%' AND NOT EXISTS ("
                "SELECT 1 FROM bootstrap_journal_records AS created "
                "WHERE created.aggregate_id=substr(graph.aggregate_id, 7) "
                "AND created.event_type='run_created' AND created.position < graph.position) LIMIT 1"
            )
        )
        if missing_metadata is not None:
            raise UnsupportedPersistenceFormatError(
                f"Invalid graph journal missing run metadata: {missing_metadata}"
            )
        if validate_only:
            return
        if await session.scalar(select(func.count()).select_from(EventV2Model)):
            logger.info("bootstrap_from_jsonl: validated journals; existing SQL is authoritative")
            return
        if not await session.scalar(text("SELECT COUNT(*) FROM bootstrap_journal_records")):
            return
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO events_v2 (position, aggregate_id, event_type, timestamp, payload, version) "
                    "SELECT position, aggregate_id, event_type, timestamp, payload, "
                    "CASE WHEN aggregate_id LIKE 'graph:%' THEN json_extract(payload, '$.position') "
                    "ELSE ROW_NUMBER() OVER (PARTITION BY aggregate_id ORDER BY position) END "
                    "FROM (SELECT DISTINCT position, aggregate_id, event_type, timestamp, payload "
                    "FROM bootstrap_journal_records) ORDER BY position"
                )
            )
            await session.flush()

            async def workflow_batches() -> AsyncIterator[list[WorkflowEvent]]:
                result = await session.stream_scalars(
                    select(EventV2Model)
                    .order_by(EventV2Model.position)
                    .execution_options(yield_per=1)
                )
                try:
                    async for model in result:
                        event = validate_stored_event(
                            aggregate_id=model.aggregate_id,
                            event_type=model.event_type,
                            payload=model.payload,
                            timestamp=model.timestamp,
                        )
                        yield [event] if event is not None else []
                finally:
                    await result.close()

            last_position = await session.scalar(select(func.max(EventV2Model.position)))
            await projection_registry.rebuild_stream(
                workflow_batches(), session, last_position=last_position
            )
    finally:
        await session.execute(text("DROP TABLE bootstrap_journal_records"))
