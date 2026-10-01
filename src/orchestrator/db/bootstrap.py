"""JSONL bootstrap for empty-DB startup.

Reads history.jsonl (written by JsonlOutboxObserver) on first startup when
events_v2 is empty.  Both the outbox format and the legacy journal format are
supported so that deployments upgrading from the pre-event-sourced schema can
recover state without re-running the original workload.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db.orm.models import EventV2Model
from orchestrator.db.access.jsonl_outbox import discover_journal_segments
from orchestrator.workflow import WorkflowEvent, deserialize_event

if TYPE_CHECKING:
    from orchestrator.db.projections import ProjectionRegistry

logger = logging.getLogger(__name__)


def _parse_jsonl_record(
    record: dict[str, Any],
) -> tuple[int | None, str, str, str, str] | None:
    """Parse a JSONL record to (position, aggregate_id, event_type, timestamp, payload_json).

    Handles two formats:

    *Outbox format* (written by ``JsonlOutboxObserver``):
        ``{"position": int, "aggregate_id": str, "event_type": str,
           "timestamp": str, "payload": dict}``

    *Legacy format* (written by ``JsonlEventJournal``):
        ``{"sequence_number": int, "run_id": str, "event_type": str,
           "timestamp": str, "payload": dict}``

    Returns ``None`` when required fields are absent or the format is unknown.
    """
    event_type = record.get("event_type")
    timestamp = record.get("timestamp")
    payload = record.get("payload")

    if not isinstance(event_type, str) or not event_type or not isinstance(timestamp, str):
        return None
    if not isinstance(payload, dict):
        return None

    if "aggregate_id" in record:
        # Outbox format — payload is already the full model-dumped dict
        position: int | None = record.get("position")
        aggregate_id = record["aggregate_id"]
        if type(position) is not int or not isinstance(aggregate_id, str) or not aggregate_id:
            return None
        payload_json = json.dumps(payload)
    elif "run_id" in record:
        # Legacy format — reconstruct a full payload that WorkflowEvent.model_validate_json
        # can parse by merging the top-level run_id/event_type/timestamp into the payload dict
        position = record.get("sequence_number")
        aggregate_id = record["run_id"]
        if (
            (position is not None and type(position) is not int)
            or not isinstance(aggregate_id, str)
            or not aggregate_id
        ):
            return None
        full_payload: dict[str, Any] = {
            "run_id": aggregate_id,
            "event_type": event_type,
            "timestamp": timestamp,
        }
        full_payload.update(cast(dict[str, Any], payload))
        payload_json = json.dumps(full_payload)
    else:
        return None

    return (position, aggregate_id, event_type, timestamp, payload_json)


def _record_batches(
    path: Path, batch_size: int = 64, batch_bytes_limit: int = 1024 * 1024
) -> Generator[list[dict[str, Any]], None, None]:
    """Read at most one batch plus its largest line into Python memory."""
    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    try:
        with path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                if batch and batch_bytes + len(line) > batch_bytes_limit:
                    yield batch
                    batch = []
                    batch_bytes = 0
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "bootstrap_from_jsonl: skipping malformed JSONL line in %s", path
                    )
                    continue
                if not isinstance(record, dict):
                    logger.warning(
                        "bootstrap_from_jsonl: skipping malformed journal record in %s", path
                    )
                    continue
                batch.append(cast(dict[str, Any], record))
                batch_bytes += len(line)
                if len(batch) == batch_size or batch_bytes >= batch_bytes_limit:
                    yield batch
                    batch = []
                    batch_bytes = 0
            if batch:
                yield batch
    except OSError as exc:
        logger.warning("bootstrap_from_jsonl: failed to read journal file %s: %s", path, exc)


async def _journal_batches(path: Path) -> AsyncIterator[list[dict[str, Any]]]:
    batches = _record_batches(path)
    try:
        while (batch := await asyncio.to_thread(next, batches, None)) is not None:
            yield batch
    finally:
        await asyncio.to_thread(batches.close)


async def bootstrap_from_jsonl(
    session: AsyncSession,
    journal_path: "Path | str | None",
    projection_registry: "ProjectionRegistry",
) -> None:
    """Seed ``events_v2`` from a JSONL journal file and rebuild projections.

    Rules:
    - If ``events_v2`` is non-empty: return immediately (no-op).
    - If ``journal_path`` is ``None`` or the file does not exist: log WARNING
      and return without raising.
    - Otherwise: read the file line by line, insert each valid record into
      ``events_v2`` (idempotent via ``INSERT OR IGNORE`` on primary-key
      conflict), then call ``projection_registry.rebuild_stream(event_batches, session)``
      and set projection checkpoints to the last inserted position.
    """
    # Guard: skip if events_v2 already has data
    count_result = await session.execute(select(func.count()).select_from(EventV2Model))
    if (count_result.scalar_one() or 0) > 0:
        logger.info("bootstrap_from_jsonl: events_v2 is non-empty, skipping bootstrap")
        return

    # Guard: validate journal path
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

    # SQLite staging preserves first-seen position ownership while bounding Python
    # memory. Sorting/deduplication must cover every discovered segment, including
    # manually reordered records and legacy records without explicit positions.
    await session.execute(
        text(
            "CREATE TEMP TABLE bootstrap_journal_records ("
            "sequence INTEGER PRIMARY KEY, position INTEGER UNIQUE, aggregate_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, timestamp TEXT NOT NULL, payload TEXT NOT NULL)"
        )
    )
    try:
        for segment_path in paths:
            async for batch in _journal_batches(segment_path):
                values: list[dict[str, Any]] = []
                for record in batch:
                    parsed = _parse_jsonl_record(record)
                    if parsed is None:
                        logger.warning(
                            "bootstrap_from_jsonl: skipping malformed journal record in %s",
                            segment_path,
                        )
                        continue
                    position, aggregate_id, event_type, timestamp, payload_json = parsed
                    values.append(
                        {
                            "position": position,
                            "aggregate_id": aggregate_id,
                            "event_type": event_type,
                            "timestamp": timestamp,
                            "payload": payload_json,
                        }
                    )
                if values:
                    await session.execute(
                        text(
                            "INSERT OR IGNORE INTO bootstrap_journal_records "
                            "(position, aggregate_id, event_type, timestamp, payload) "
                            "VALUES (:position, :aggregate_id, :event_type, :timestamp, :payload)"
                        ),
                        values,
                    )
        await session.execute(
            text(
                "CREATE TEMP TABLE bootstrap_ordered_facts (sequence INTEGER PRIMARY KEY, position INTEGER UNIQUE, version INTEGER NOT NULL)"
            )
        )
        try:
            await session.execute(
                text(
                    "INSERT INTO bootstrap_ordered_facts (sequence, position, version) "
                    "WITH ordered AS ("
                    " SELECT sequence, position, aggregate_id FROM bootstrap_journal_records WHERE position IS NOT NULL"
                    " UNION ALL"
                    " SELECT sequence, (SELECT COALESCE(MAX(position), -1) FROM bootstrap_journal_records)"
                    " + ROW_NUMBER() OVER (ORDER BY sequence), aggregate_id"
                    " FROM bootstrap_journal_records WHERE position IS NULL"
                    ") SELECT sequence, position, ROW_NUMBER() OVER (PARTITION BY aggregate_id ORDER BY position) FROM ordered"
                )
            )
            # Window sorting carries scalar identity only. The final indexed scan
            # joins one payload at a time rather than sorting multi-megabyte bodies.
            await session.execute(
                text(
                    "INSERT OR IGNORE INTO events_v2 (position, aggregate_id, event_type, timestamp, payload, version) "
                    "SELECT facts.position, records.aggregate_id, records.event_type, records.timestamp, records.payload, facts.version "
                    "FROM bootstrap_ordered_facts AS facts JOIN bootstrap_journal_records AS records ON records.sequence = facts.sequence "
                    "ORDER BY facts.position"
                )
            )
        finally:
            await session.execute(text("DROP TABLE bootstrap_ordered_facts"))
    finally:
        await session.execute(text("DROP TABLE bootstrap_journal_records"))
    await session.flush()

    async def workflow_batches() -> AsyncIterator[list[WorkflowEvent]]:
        result = await session.stream_scalars(
            select(EventV2Model).order_by(EventV2Model.position).execution_options(yield_per=1)
        )
        try:
            async for models in result.partitions(1):
                events: list[WorkflowEvent] = []
                for model in models:
                    try:
                        events.append(deserialize_event(model.event_type, model.payload))
                    except ValueError:
                        logger.debug(
                            "bootstrap_from_jsonl: skipping unknown event type %s at position %s",
                            model.event_type,
                            model.position,
                        )
                yield events
        finally:
            await result.close()

    last_result = await session.execute(
        select(func.max(EventV2Model.position), func.count()).select_from(EventV2Model)
    )
    last_position, event_count = last_result.one()
    if not event_count:
        logger.info("bootstrap_from_jsonl: no valid records, leaving projections unchanged")
        return
    await projection_registry.rebuild_stream(
        workflow_batches(), session, last_position=last_position
    )
    logger.info(
        "bootstrap_from_jsonl: seeded %d events into events_v2, rebuilt projections", event_count
    )
