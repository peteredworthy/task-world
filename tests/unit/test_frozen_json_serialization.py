"""JSON-valued frozen maps serialize directly, with output unchanged."""

from __future__ import annotations

from pydantic import BaseModel

from orchestrator.graph import FrozenJsonValue, FrozenMap, freeze_json


class _Holder(BaseModel):
    payload: FrozenMap[str, FrozenJsonValue]
    labels: FrozenMap[str, str]


def _holder() -> _Holder:
    payload = freeze_json(
        {"name": "worker", "nested": {"items": [1, 2.5, None, True], "empty": {}}, "none": None}
    )
    assert isinstance(payload, FrozenMap)
    return _Holder(payload=payload, labels=FrozenMap({"kind": "worker"}))


def test_json_mode_emits_plain_json_for_json_valued_maps() -> None:
    assert _holder().model_dump(mode="json", exclude_none=True) == {
        "payload": {
            "name": "worker",
            "nested": {"items": [1, 2.5, None, True], "empty": {}},
            "none": None,
        },
        "labels": {"kind": "worker"},
    }


def test_python_mode_keeps_frozen_sequences_as_tuples() -> None:
    dumped = _holder().model_dump()
    assert dumped["payload"]["nested"]["items"] == (1, 2.5, None, True)


def test_json_round_trip_restores_an_equal_model() -> None:
    holder = _holder()
    assert _Holder.model_validate_json(holder.model_dump_json()) == holder
