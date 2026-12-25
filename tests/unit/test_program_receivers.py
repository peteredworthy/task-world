"""Typed values join on named ports, and a delivered observation keeps its receipt."""

from __future__ import annotations

from functools import cache
import json
from typing import Any

import pytest

from orchestrator.config import RoutineConfig
from orchestrator.graph import EventEnvelope, node_states_view, program_inputs, program_result
from scripts.backend_recovery.inventories import observe
from tests.unit.delivery_stories import approved
from tests.unit.graph_program_harness import ProgramRun, Turn, routine_source

STOCK = {"before": ["paper", "pens", "paper"], "after": ["pens"]}
# Each reader is named for its shift, so a value can only find its port by the binding.
SHIFT = {"before": "opening", "after": "closing"}


def _submit(run: ProgramRun, turn: Turn) -> list[EventEnvelope]:
    if turn.kind == "check":
        inputs = program_inputs(run.state, turn.node)
        return run.submit(turn, (0, json.dumps(observe("difference", inputs))))
    packet = turn.packet()
    if packet["node"] == "report":
        return run.submit(turn, {**packet["inputs"]["difference"], "summary": "Missing paper."})
    assert packet["inputs"] == {}
    (port,) = [port for port, node in SHIFT.items() if node == packet["node"]]
    return run.submit(turn, {"names": STOCK[port]})


@cache
def compared(first: str) -> ProgramRun:
    """Both readers run at once. `first` is the one that finishes first."""
    commands = {"inventory-difference": ["/usr/bin/true"]}
    source = routine_source("compare-inventories")
    nodes = source["graph"]["nodes"]
    for port, node in SHIFT.items():
        nodes[node] = nodes.pop(port)
        nodes["difference"]["inputs"][port]["from"] = f"{node}.data"
    run = ProgramRun(
        RoutineConfig.model_validate(source), commands, parameters=approved(commands)
    ).start()
    readers = run.start_ready()
    assert set(readers) == {"program-opening", "program-closing"}
    leading = readers.pop(f"program-{SHIFT[first]}")
    _submit(run, leading)
    assert run.start_ready() == {}, "the join must wait for both readers"
    _submit(run, *readers.values())
    for node in ("program-difference", "program-report"):
        (turn,) = run.start_ready().values()
        assert turn.node == node
        _submit(run, turn)
    return run


@pytest.mark.parametrize("first", ["before", "after"])
def test_a_join_receives_each_value_on_its_own_port_in_either_order(first: str) -> None:
    run = compared(first)
    before, after, difference, report = (
        run.records("semantic_artifact", producer=name)[0]
        for name in ("opening", "closing", "difference", "report")
    )
    assert program_inputs(run.state, "program-difference") == {
        name: {"names": names} for name, names in STOCK.items()
    }
    assert difference["value"]["source_record_ids"] == [after["record_id"], before["record_id"]]
    assert difference["value"]["content"] == {"missing": ["paper"], "summary": ""}
    assert report["value"]["source_record_ids"] == [difference["record_id"]]
    source = run.seen("program-report")[0].packet()["sources"]["difference"]
    assert source["producer"] == "program-difference"
    result = program_result(run.state)
    assert result["content"] == {"missing": ["paper"], "summary": "Missing paper."}
    assert result["record_id"] == report["record_id"]
    assert not run.records("check_result") and not run.records("verification_report")


def test_a_repeated_delivery_returns_the_first_receipt_and_a_changed_one_conflicts() -> None:
    run = compared("before").fork()
    (turn,) = run.seen("program-difference")
    states = node_states_view(run.state)

    repeated = _submit(run, turn)
    changed = run.submit(turn, (0, json.dumps({"missing": [], "summary": ""})))

    assert [event.event_type for event in repeated] == ["callback_duplicate_returned"]
    assert [event.event_type for event in changed] == ["callback_rejected_conflict"]
    assert len(run.records("semantic_artifact", producer="difference")) == 1
    assert node_states_view(run.state) == states


@pytest.mark.parametrize("damage", ["absent", "empty"])
def test_a_result_needs_the_output_of_every_command_behind_it(damage: str) -> None:
    run = compared("before")

    def without_output(event: EventEnvelope) -> dict[str, Any]:
        value = event.payload.get("value")
        if event.event_type != "output_record_accepted" or not isinstance(value, dict):
            return event.payload
        proof = value.get("provenance") or {}
        if proof.get("source") != "data_command":
            return event.payload
        kept = {key: item for key, item in proof.items() if key != "stdout_ref"}
        if damage == "empty":
            kept["stdout_ref"] = None
        return {**event.payload, "value": {**value, "provenance": kept}}

    with pytest.raises(ValueError, match="command evidence|successful invocation receipt"):
        program_result(run.replay(without_output))
