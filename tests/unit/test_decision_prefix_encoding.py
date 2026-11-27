"""Pure bounded codec controls for protected decision replay prefixes."""

from __future__ import annotations

import base64
import hashlib
import json
import random
import zlib
from datetime import UTC, datetime
from typing import Any

import pytest

from orchestrator.graph import Actor, ActorKind, EventEnvelope
from orchestrator.graph_runtime import (
    MAX_DECISION_PREFIX_EVENTS,
    MAX_DECISION_PREFIX_EXPANDED_BYTES,
    CompressedDecisionPrefix,
    decode_decision_prefix,
    encode_decision_prefix,
)

pytestmark = pytest.mark.graph_qualification


def _events() -> tuple[EventEnvelope, ...]:
    return tuple(
        EventEnvelope(
            event_id=f"event-{index}",
            event_type="node_created",
            run_id="run",
            position=index,
            schema_version=1,
            actor=Actor(kind=ActorKind.SYSTEM, id="test"),
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            payload={"node_id": f"node-{index}", "kind": "worker", "title": "Résumé"},
        )
        for index in (1, 2)
    )


def _encoded(raw: bytes, *, event_count: int = 2) -> CompressedDecisionPrefix:
    return CompressedDecisionPrefix(
        event_count=event_count,
        decoded_size_bytes=len(raw),
        decoded_sha256="sha256:" + hashlib.sha256(raw).hexdigest(),
        data=base64.b64encode(zlib.compress(raw)).decode("ascii"),
    )


def _decode(encoded: CompressedDecisionPrefix) -> tuple[EventEnvelope, ...]:
    return decode_decision_prefix(
        encoded, graph_position=2, run_id="run", expected_hash=encoded.decoded_sha256
    )


def test_complete_compressed_prefix_round_trips_unicode_and_event_identity() -> None:
    events = _events()
    encoded = encode_decision_prefix(events)
    assert encoded is not None
    assert _decode(encoded) == events


@pytest.mark.parametrize("corruption", ["base64", "zlib", "truncated", "trailing", "concatenated"])
def test_invalid_or_nonterminal_compression_streams_are_rejected(corruption: str) -> None:
    encoded = encode_decision_prefix(_events())
    assert encoded is not None
    compressed = base64.b64decode(encoded.data)
    if corruption == "base64":
        data = "%not-base64"
    else:
        content = {
            "zlib": b"not a zlib stream",
            "truncated": compressed[:-1],
            "trailing": compressed + b"suffix",
            "concatenated": compressed + compressed,
        }[corruption]
        data = base64.b64encode(content).decode("ascii")
    with pytest.raises(ValueError, match="prefix"):
        _decode(encoded.model_copy(update={"data": data}))


@pytest.mark.parametrize("size_delta", [-1, 1])
def test_advertised_expanded_length_must_match_exactly(size_delta: int) -> None:
    encoded = encode_decision_prefix(_events())
    assert encoded is not None
    with pytest.raises(ValueError, match="prefix"):
        _decode(
            encoded.model_copy(
                update={"decoded_size_bytes": encoded.decoded_size_bytes + size_delta}
            )
        )


def test_decompression_stops_at_advertised_size_before_json_parsing() -> None:
    bomb = b"x" * (MAX_DECISION_PREFIX_EXPANDED_BYTES + 1)
    encoded = CompressedDecisionPrefix(
        event_count=2,
        decoded_size_bytes=2,
        decoded_sha256="sha256:" + hashlib.sha256(bomb).hexdigest(),
        data=base64.b64encode(zlib.compress(bomb)).decode("ascii"),
    )
    with pytest.raises(ValueError, match="stream or size"):
        _decode(encoded)


@pytest.mark.parametrize(
    "field,value",
    [
        ("decoded_size_bytes", MAX_DECISION_PREFIX_EXPANDED_BYTES + 1),
        ("decoded_size_bytes", True),
        ("event_count", MAX_DECISION_PREFIX_EVENTS + 1),
        ("version", 2),
        ("encoding", "gzip"),
    ],
)
def test_codec_boundary_rejects_unsupported_metadata(field: str, value: Any) -> None:
    encoded = encode_decision_prefix(_events())
    assert encoded is not None
    data = encoded.model_dump(mode="json")
    data[field] = value
    with pytest.raises(ValueError):
        CompressedDecisionPrefix.model_validate(data)


@pytest.mark.parametrize(
    "corruption", ["duplicate_frame", "gap", "foreign_run", "extra_event", "unknown_event"]
)
def test_complete_prefix_requires_exact_count_run_and_contiguous_positions(
    corruption: str,
) -> None:
    records = [event.model_dump(mode="json") for event in _events()]
    if corruption == "duplicate_frame":
        records[1] = records[0]
    elif corruption == "gap":
        records[1]["position"] = 3
    elif corruption == "foreign_run":
        records[1]["run_id"] = "another-run"
    elif corruption == "unknown_event":
        records[1]["event_type"] = "unregistered_event"
    else:
        records.append(records[-1])
    raw = json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    with pytest.raises(ValueError, match="prefix"):
        _decode(_encoded(raw))


def test_opaque_event_ids_may_recur_at_distinct_canonical_positions() -> None:
    first, second = _events()
    events = (first, second.model_copy(update={"event_id": first.event_id}))
    encoded = encode_decision_prefix(events)
    assert encoded is not None
    assert _decode(encoded) == events


@pytest.mark.parametrize("raw", [b"not-json", b"{}", b"[{}]", b"[1,2]"])
def test_malformed_event_envelopes_are_rejected_before_import(raw: bytes) -> None:
    with pytest.raises(ValueError, match="prefix"):
        _decode(_encoded(raw))


def test_duplicate_json_keys_and_noncanonical_encoding_are_rejected() -> None:
    raw = json.dumps([event.model_dump(mode="json") for event in _events()], indent=2).encode()
    with pytest.raises(ValueError, match="canonical"):
        _decode(_encoded(raw))
    canonical = json.dumps(
        [event.model_dump(mode="json") for event in _events()],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    duplicate = canonical.replace(b'"position":1', b'"position":1,"position":1')
    with pytest.raises(ValueError, match="canonical"):
        _decode(_encoded(duplicate))


def test_decoded_bytes_remain_bound_to_the_receipt_hash() -> None:
    encoded = encode_decision_prefix(_events())
    assert encoded is not None
    with pytest.raises(ValueError, match="identity"):
        decode_decision_prefix(
            encoded, graph_position=2, run_id="run", expected_hash="sha256:" + "0" * 64
        )


def test_capture_declines_prefixes_exceeding_expanded_or_encoded_limits() -> None:
    event = _events()[0]
    assert encode_decision_prefix((event,) * (MAX_DECISION_PREFIX_EVENTS + 1)) is None
    huge = event.model_copy(update={"payload": {"text": "x" * MAX_DECISION_PREFIX_EXPANDED_BYTES}})
    assert encode_decision_prefix((huge,)) is None
    unpredictable = random.Random(7).randbytes(400_000).hex()
    incompressible = event.model_copy(update={"payload": {"text": unpredictable}})
    assert encode_decision_prefix((incompressible,)) is None
