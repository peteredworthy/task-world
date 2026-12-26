"""Actual rendered verifier keeps exact frozen task ground truth under bounds."""

from copy import deepcopy
import json

import pytest

from orchestrator.graph_runtime import render_graph_node_prompt
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from tests.unit.test_graph_decisions import _verification_events
from tests.unit.test_verification_evidence_context import _audit_events, _verifier_context


def _events(stage: str, content: str, *, optional_size: int = 0):
    events = _audit_events() if stage == "final_audit" else _verification_events()
    updated = []
    for event in events:
        payload = deepcopy(event.payload)
        if payload.get("schema") == "RoutineSnapshot":
            feature = dict(payload["value"].get("dynamic_feature") or {})
            feature.update(
                feature_spec_path="FROZEN_TASK.md",
                feature_spec_content=content,
                optional_debug="x" * optional_size,
            )
            payload["value"]["dynamic_feature"] = feature
        updated.append(event.model_copy(update={"payload": payload}))
    return updated


@pytest.mark.parametrize("stage", ["effectful_batch", "final_audit"])
def test_required_normative_spec_survives_optional_snapshot_omission(stage: str) -> None:
    content = "Independently inspect the exact candidate. A mismatch reason must be JSON with kind, path, expected_text and observed_text."
    prompt = render_graph_node_prompt(
        _verifier_context(_events(stage, content, optional_size=100_000))
    )
    packet, _ = json.JSONDecoder().raw_decode(prompt.split("Verification decision packet:\n", 1)[1])
    assert "input/output pairs" in prompt and "MagicMock" in prompt
    task = packet["bound_evidence"]["feature_specification"]
    assert task["availability"] == "available"
    assert task["path"] == "FROZEN_TASK.md" and task["content"] == content
    assert task["source_record_id"] == "routine-snapshot-record"
    assert packet.get("omitted_optional_sections")
    assert "candidate_inspections" in packet["bound_evidence"]
    assert "protocol_history" in packet["bound_evidence"]


@pytest.mark.parametrize("stage", ["effectful_batch", "final_audit"])
def test_oversized_required_task_refuses_instead_of_losing_ground_truth(stage: str) -> None:
    with pytest.raises(InvalidExecutionContractError, match="required decision"):
        render_graph_node_prompt(_verifier_context(_events(stage, "ground truth " * 5000)))
