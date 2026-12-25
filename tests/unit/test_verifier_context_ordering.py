"""Frozen verifier contexts order check observations by canonical event position."""

from __future__ import annotations

from copy import deepcopy
import json
import os
import subprocess
import sys
from typing import Any

import pytest

from orchestrator.graph import candidate_inspection_digest
from tests.unit.test_candidate_inspection_validation import _payload
from tests.unit.test_verification_evidence_context import _audit_events


pytestmark = pytest.mark.graph_qualification


# Imports only the graph kernel: each hash seed needs a new interpreter.
_RESOLVE_CONTEXT = """
import json, sys
from orchestrator.graph import EventEnvelope, build_projection, resolve_decision_context
events = [EventEnvelope.model_validate(event) for event in json.load(sys.stdin)]
context = resolve_decision_context(build_projection(events), "planner-plan")
print(json.dumps(context.protected_question_context(), sort_keys=True))
"""


def _inspection_audit_events() -> list[dict[str, Any]]:
    events = []
    for event in _audit_events():
        payload = deepcopy(event.payload)
        if event.event_type == "file_state_accepted":
            specimen = _payload()
            facts = specimen["git"]["diff_summary"]["candidate_inspection"]
            facts.update(
                file_state_record_id=payload["record_id"],
                snapshot_id=payload["snapshot_id"],
                snapshot_ref=payload["git"]["ref"],
            )
            payload["paths"] = specimen["paths"]
            payload["git"]["diff_summary"] = {
                "candidate_inspection": facts,
                "candidate_inspection_sha256": candidate_inspection_digest(facts),
            }
        events.append(event.model_copy(update={"payload": payload}).model_dump(mode="json"))
    return events


def test_frozen_audit_context_matches_across_fresh_hash_seed_processes() -> None:
    events = json.dumps(_inspection_audit_events())
    contexts = []
    for seed in ("0", "1", "2", "3"):
        result = subprocess.run(
            [sys.executable, "-c", _RESOLVE_CONTEXT],
            input=events,
            env={**os.environ, "PYTHONHASHSEED": seed},
            check=True,
            capture_output=True,
            text=True,
        )
        context = json.loads(result.stdout)
        checks = context["candidate_inspections"][0]["check_receipt_positions"]
        assert len(checks) == 2, "The final audit must observe both batch and final checks."
        assert checks == sorted(checks, key=lambda row: (row["graph_position"], row["record_id"]))
        contexts.append(context)
    assert all(context == contexts[0] for context in contexts[1:]), (
        "All frozen context fields must survive fresh-process hash randomization."
    )
