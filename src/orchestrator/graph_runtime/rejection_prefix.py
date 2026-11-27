"""Bounded, integrity-checked storage of complete decision replay prefixes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import zlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, TypeAdapter

from orchestrator.graph import EVENT_PAYLOAD_SPECS, BoundaryValidationError, EventEnvelope


MAX_DECISION_PREFIX_EVENTS = 4_096
MAX_DECISION_PREFIX_EXPANDED_BYTES = 8 * 1024 * 1024
MAX_DECISION_PREFIX_ENCODED_BYTES = 384 * 1024


class CompressedDecisionPrefix(BaseModel):
    """The encoded form is sealed by its containing protected receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    encoding: Literal["zlib-base64"] = "zlib-base64"
    event_count: StrictInt = Field(ge=0, le=MAX_DECISION_PREFIX_EVENTS)
    decoded_size_bytes: StrictInt = Field(ge=2, le=MAX_DECISION_PREFIX_EXPANDED_BYTES)
    decoded_sha256: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    data: StrictStr = Field(min_length=1, max_length=MAX_DECISION_PREFIX_ENCODED_BYTES)


_PrefixEvents = Annotated[tuple[EventEnvelope, ...], Field(max_length=MAX_DECISION_PREFIX_EVENTS)]


def decision_prefix_bytes(events: tuple[EventEnvelope, ...]) -> bytes:
    return json.dumps(
        [event.model_dump(mode="json") for event in events],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def encode_decision_prefix(
    events: tuple[EventEnvelope, ...],
) -> CompressedDecisionPrefix | None:
    """Return a complete bounded encoding, or truthfully decline oversized data."""
    if len(events) > MAX_DECISION_PREFIX_EVENTS:
        return None
    raw = decision_prefix_bytes(events)
    if len(raw) > MAX_DECISION_PREFIX_EXPANDED_BYTES:
        return None
    encoded = base64.b64encode(zlib.compress(raw)).decode("ascii")
    if len(encoded) > MAX_DECISION_PREFIX_ENCODED_BYTES:
        return None
    return CompressedDecisionPrefix(
        event_count=len(events),
        decoded_size_bytes=len(raw),
        decoded_sha256="sha256:" + hashlib.sha256(raw).hexdigest(),
        data=encoded,
    )


def validate_decision_prefix(
    events: tuple[EventEnvelope, ...],
    *,
    graph_position: int,
    run_id: str,
    expected_hash: str,
) -> tuple[EventEnvelope, ...]:
    """Validate completeness and identity before any isolated-store import."""
    if len(events) != graph_position or len(events) > MAX_DECISION_PREFIX_EVENTS:
        raise BoundaryValidationError("decision receipt prefix event count mismatch")
    for position, event in enumerate(events, start=1):
        if (
            event.position != position
            or event.run_id != run_id
            or event.event_type not in EVENT_PAYLOAD_SPECS
        ):
            raise BoundaryValidationError("decision receipt prefix event identity mismatch")
    raw = decision_prefix_bytes(events)
    if len(raw) > MAX_DECISION_PREFIX_EXPANDED_BYTES:
        raise BoundaryValidationError("decision receipt prefix expanded size exceeds limit")
    if "sha256:" + hashlib.sha256(raw).hexdigest() != expected_hash:
        raise BoundaryValidationError("decision receipt prefix hash mismatch")
    return events


def decode_decision_prefix(
    encoded: CompressedDecisionPrefix,
    *,
    graph_position: int,
    run_id: str,
    expected_hash: str,
) -> tuple[EventEnvelope, ...]:
    """Bound decompression before parsing, then validate the exact canonical prefix."""
    if encoded.event_count != graph_position or encoded.decoded_sha256 != expected_hash:
        raise BoundaryValidationError("decision receipt encoded prefix identity mismatch")
    try:
        compressed = base64.b64decode(encoded.data, validate=True)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, encoded.decoded_size_bytes + 1)
    except (binascii.Error, ValueError, zlib.error) as exc:
        raise BoundaryValidationError("decision receipt prefix encoding is invalid") from exc
    if (
        len(raw) != encoded.decoded_size_bytes
        or not decoder.eof
        or decoder.unconsumed_tail
        or decoder.unused_data
    ):
        raise BoundaryValidationError("decision receipt prefix stream or size is invalid")
    if "sha256:" + hashlib.sha256(raw).hexdigest() != encoded.decoded_sha256:
        raise BoundaryValidationError("decision receipt decoded prefix hash mismatch")
    try:
        events = TypeAdapter[tuple[EventEnvelope, ...]](_PrefixEvents).validate_json(raw)
    except ValueError as exc:
        raise BoundaryValidationError("decision receipt prefix envelopes are invalid") from exc
    if decision_prefix_bytes(events) != raw:
        raise BoundaryValidationError("decision receipt prefix is not canonical")
    return validate_decision_prefix(
        events, graph_position=graph_position, run_id=run_id, expected_hash=expected_hash
    )
