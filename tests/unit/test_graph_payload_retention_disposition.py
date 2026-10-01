"""Every field needs a deliberate disposition when event schemas evolve."""

from dataclasses import replace

import pytest
from pydantic import create_model

from orchestrator.graph import EVENT_PAYLOAD_SPECS, payload_model_fields


@pytest.mark.parametrize("event_type", ["node_created", "callback_accepted", "outbox_requeued"])
@pytest.mark.parametrize("mode", ["projection", "light", "summary", "node_detail"])
def test_new_optional_payload_field_requires_a_disposition(event_type: str, mode: str) -> None:
    spec = EVENT_PAYLOAD_SPECS[event_type]
    evolved_model = create_model(
        f"Extended{spec.model.__name__}",
        __base__=spec.model,
        newly_added_instruction=(str | None, None),
    )
    other_mode_decisions = {
        other_mode: getattr(spec, other_mode) | {"newly_added_instruction"}
        for other_mode in ("projection", "light", "summary", "node_detail")
        if other_mode != mode
    }
    with pytest.raises(ValueError, match=f"{mode} undecided.*newly_added_instruction"):
        replace(spec, model=evolved_model, **other_mode_decisions)


@pytest.mark.parametrize("mode", ["projection", "light", "summary", "node_detail"])
def test_every_mode_has_disjoint_and_exhaustive_dispositions(mode: str) -> None:
    for event_type, spec in EVENT_PAYLOAD_SPECS.items():
        retained = getattr(spec, mode)
        discarded = getattr(spec, f"{mode}_discard")
        assert not retained & discarded, (event_type, mode)
        assert retained | discarded == payload_model_fields(spec.model) | spec.envelope_fields


@pytest.mark.parametrize("mode", ["projection", "light", "summary", "node_detail"])
def test_stale_or_overlapping_discard_decisions_are_rejected(mode: str) -> None:
    spec = EVENT_PAYLOAD_SPECS["node_created"]
    discarded = getattr(spec, f"{mode}_discard")
    with pytest.raises(ValueError, match=f"{mode} fields are not serialized: stale_field"):
        replace(spec, **{f"{mode}_discard": discarded | {"stale_field"}})
    with pytest.raises(ValueError, match=f"{mode} fields both kept and discarded: node_id"):
        replace(spec, **{f"{mode}_discard": discarded | {"node_id"}})


def test_worker_notes_are_retained_for_execution_and_detail_but_compact_reads_stay_bounded() -> (
    None
):
    node = EVENT_PAYLOAD_SPECS["node_created"]
    assert "implementation_notes" in node.projection
    assert "implementation_notes" in node.node_detail
    for mode in ("light", "summary"):
        assert "implementation_notes" in getattr(node, f"{mode}_discard")
        assert "implementation_notes" not in getattr(node, mode)
    for event_type in ("callback_accepted", "callback_duplicate_returned"):
        callback = EVENT_PAYLOAD_SPECS[event_type]
        for mode in ("light", "node_detail"):
            assert "payload" in getattr(callback, f"{mode}_discard")
            assert "payload" not in getattr(callback, mode)
    outbox = EVENT_PAYLOAD_SPECS["outbox_requeued"]
    assert not outbox.light
    assert not outbox.node_detail
