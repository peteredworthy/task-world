"""Explicit graph-only persistence format; unsupported history is never upgraded."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

if TYPE_CHECKING:
    from orchestrator.workflow import WorkflowEvent

DATABASE_FORMAT_VERSION = 1
JOURNAL_FORMAT_VERSION = 1


class UnsupportedPersistenceFormatError(ValueError):
    """Stored input is outside the supported graph-only persistence contract."""


class JournalRecord(BaseModel):
    """One current SQL outbox record, with explicit format and stable identity."""

    model_config = ConfigDict(extra="forbid", strict=True)

    format_version: int
    position: int = Field(ge=1)
    aggregate_id: str = Field(min_length=1)
    event_type: str = Field(min_length=1)
    timestamp: str = Field(min_length=1)
    payload: dict[str, Any]


def _validate_run_metadata(metadata: Mapping[str, Any]) -> None:
    """Use current domain schemas for both canonical and materialized metadata.

    The event keeps JSON-shaped values for durable replay. Validating its outer
    shape alone would let unsupported routine modes or policies enter SQL and
    fail only when a later product operation tries to use them.
    """
    from orchestrator.config import (
        AgentRunnerType,
        EnvFileSpec,
        MergeStrategy,
        RoutineConfig,
        RoutineSource,
    )
    from orchestrator.graph import ReliablePlanRuntimeLimits
    from orchestrator.graph_runtime import GraphExecutionBudget
    from orchestrator.state import ModelTokenUsage

    if metadata["status"] != "draft":
        raise UnsupportedPersistenceFormatError(
            "Unsupported run creation: graph runs begin as drafts"
        )
    if metadata["routine_embedded"] is not None:
        RoutineConfig.model_validate_json(json.dumps(metadata["routine_embedded"]))
    TypeAdapter(RoutineSource | None).validate_python(metadata["routine_source"])
    TypeAdapter(AgentRunnerType | None).validate_python(metadata["runner_type"])
    TypeAdapter(MergeStrategy | None).validate_python(metadata["merge_strategy"])
    TypeAdapter(list[EnvFileSpec]).validate_json(json.dumps(metadata["env_file_specs"]))
    TypeAdapter(list[ModelTokenUsage] | None).validate_json(
        json.dumps(metadata["token_usage_by_model"])
    )
    TypeAdapter(list[datetime | None]).validate_python(
        [
            metadata["created_at"],
            metadata["updated_at"],
            metadata["started_at"],
            metadata["completed_at"],
            metadata["agent_runner_started_at"],
        ]
    )
    config = TypeAdapter(dict[str, Any]).validate_python(metadata["config"])
    ReliablePlanRuntimeLimits.model_validate(
        {key: config[key] for key in ReliablePlanRuntimeLimits.model_fields if key in config}
    )
    if "graph_execution_budget" in config:
        GraphExecutionBudget.model_validate(config["graph_execution_budget"])
    if "task_units" in config and not isinstance(config["task_units"], bool):
        raise ValueError("task_units must be true or false")


def validate_materialized_run_metadata(metadata: Mapping[str, Any]) -> None:
    """Refuse unsupported current-schema run rows before they reach readback.

    Run rows store creation metadata, including draft status; graph events own
    all applied lifecycle. This checks supported values without reconstructing
    history or requiring a graph to have been initialized for a valid draft.
    """
    try:
        _validate_run_metadata(metadata)
    except (ValidationError, KeyError, TypeError, ValueError) as exc:
        raise UnsupportedPersistenceFormatError(
            f"Unsupported materialized run metadata {metadata['id']!r}: {exc}"
        ) from exc


def validate_stored_event(
    *, aggregate_id: str, event_type: str, payload: str, timestamp: str
) -> WorkflowEvent | None:
    """Validate current graph envelopes or their supported workflow metadata.

    Graph envelopes have a distinct aggregate shape. Event type alone cannot
    distinguish them: ``clarification_requested`` is also a UI bridge event.
    Return only workflow facts for the run-metadata projector.
    """
    from orchestrator.graph import EVENT_PAYLOAD_MODELS, EventEnvelope
    from orchestrator.workflow import RunCreated, deserialize_event

    try:
        raw = json.loads(payload)
        if not isinstance(raw, dict):
            raise UnsupportedPersistenceFormatError("Unsupported event payload: expected object")
        persisted_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if aggregate_id.startswith("graph:"):
            envelope = EventEnvelope.model_validate_json(payload)
            if (
                aggregate_id != f"graph:{envelope.run_id}"
                or envelope.event_type != event_type
                or envelope.timestamp != persisted_at
                or envelope.schema_version != 1
                or envelope.position < 1
            ):
                raise UnsupportedPersistenceFormatError(
                    "Unsupported graph envelope identity or format"
                )
            model = EVENT_PAYLOAD_MODELS.get(event_type)
            if model is None:
                raise UnsupportedPersistenceFormatError(f"Unsupported graph event: {event_type}")
            model.model_validate_json(json.dumps(envelope.payload))
            return None
        event = deserialize_event(event_type, payload)
        if (
            event.run_id != aggregate_id
            or event.event_type != event_type
            or event.timestamp != persisted_at
        ):
            raise UnsupportedPersistenceFormatError("Unsupported workflow event identity")
        if isinstance(event, RunCreated):
            _validate_run_metadata(event.model_dump(mode="json"))
        return event
    except (ValidationError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, UnsupportedPersistenceFormatError):
            raise
        raise UnsupportedPersistenceFormatError(
            f"Invalid or unsupported persisted {event_type}: {exc}"
        ) from exc


def validate_journal_record(record: dict[str, Any]) -> JournalRecord:
    """Reject old envelopes and legacy bodies, even inside a current envelope."""
    try:
        parsed = JournalRecord.model_validate(record)
    except ValidationError as exc:
        raise UnsupportedPersistenceFormatError(f"Invalid journal format: {exc}") from exc
    if parsed.format_version != JOURNAL_FORMAT_VERSION:
        raise UnsupportedPersistenceFormatError(
            f"Unsupported journal format {parsed.format_version}; expected {JOURNAL_FORMAT_VERSION}"
        )
    validate_stored_event(
        aggregate_id=parsed.aggregate_id,
        event_type=parsed.event_type,
        payload=json.dumps(parsed.payload),
        timestamp=parsed.timestamp,
    )
    return parsed
