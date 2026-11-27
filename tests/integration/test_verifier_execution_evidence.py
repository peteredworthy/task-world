"""Observe the exact verifier input after real candidate/check execution."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.runners import ExecutionContext
from orchestrator.graph import (
    output_record_payloads_view,
    reduce_event,
    resolve_verification_decision_context,
)
from tests.integration.test_graph_decision_runtime import _exercise_runtime_check_verifier
from tests.unit.graph_test_utils import event as graph_event


pytestmark = pytest.mark.graph_qualification


async def test_verifier_receives_originating_worker_baseline_and_exact_check_receipt(
    tmp_path: Path,
) -> None:
    observed: list[dict[str, Any]] = []
    verifier_executions: list[str] = []

    def prepare(worktree: Path) -> None:
        (worktree / "README.md").write_text("pre-existing tracked edits\n")
        (worktree / "preexisting-note.txt").write_text("pre-existing untracked bytes\n")
        (worktree / ".claude").mkdir()
        (worktree / ".claude" / "settings.local.json").write_text("{}\n")
        (worktree / ".worktree-manifest.json").write_text("{}\n")
        with (worktree / ".git" / "info" / "exclude").open("a") as exclude:
            exclude.write(".claude/settings.local.json\n.worktree-manifest.json\n")

    def observe(context: ExecutionContext) -> None:
        assert context.execution_id is not None
        verifier_executions.append(context.execution_id)
        encoded = context.prompt.split("Verification decision packet:\n", 1)[1]
        packet, _ = json.JSONDecoder().raw_decode(encoded)
        evidence = packet["bound_evidence"]
        boundary = evidence["execution_boundaries"][0]
        assert boundary["availability"] == "available", boundary
        assert boundary["producer_execution_id"] != context.execution_id
        assert boundary["baseline_status_entry_count"] == 2
        assert boundary["baseline_status_entries_omitted"] == 0
        assert {entry["path"] for entry in boundary["baseline_status_entries"]} == {
            "README.md",
            "preexisting-note.txt",
        }
        assert boundary["baseline_tree_sha"] != boundary["candidate_tree_sha"]
        assert (
            "different snapshot hashes alone do not prove a source deletion"
            in boundary["observation_scope"]
        )
        records = {
            row["record_id"]: row["record_payload"] for row in evidence["canonical_evidence"]
        }
        candidate = records[boundary["candidate_record_id"]]
        assert candidate["provenance"]["producer_execution_id"] == boundary["producer_execution_id"]
        file_state = next(row for row in records.values() if row.get("schema") == "FileStateRecord")
        assert file_state["counts"] == {
            "tracked": 0,
            "untracked": 0,
            "ignored": 0,
            "rejected_paths": 0,
        }
        assert file_state["tracked_paths_omitted"] == file_state["untracked_paths_omitted"] == 0
        receipt = evidence["mandatory_check_receipts"][0]
        assert receipt["command_text"] == "sh -c printf runtime-check-ran; exit 0"
        assert records[receipt["record_id"]]["value"]["command"]["argv"] == [
            "sh",
            "-c",
            "printf runtime-check-ran; exit 0",
        ]
        assert receipt["execution_snapshot_id"] == boundary["candidate_snapshot_id"]
        assert records[receipt["record_id"]]["value"]["stdout_tail"] == "runtime-check-ran"
        assert not evidence["unavailable_evidence"]
        observed.append(evidence)

    events, projection = await _exercise_runtime_check_verifier(
        tmp_path,
        check_exit_code=0,
        expected_outcome="passed",
        prepare_worktree=prepare,
        observe_verifier=observe,
    )
    assert len(observed) == 1
    verifier_baseline = next(
        event.payload
        for event in events
        if event.event_type == "runner_baseline_recorded"
        and event.payload.get("execution_id") == verifier_executions[0]
    )
    candidate_id = observed[0]["execution_boundaries"][0]["candidate_record_id"]
    forged = output_record_payloads_view(projection)[candidate_id].model_dump(
        mode="json", by_alias=True
    )
    forged["record_id"] = forged["candidate_id"] = "forged-candidate"
    forged["provenance"] = {
        "producer_execution_id": verifier_executions[0],
        "producer_lease_id": verifier_baseline["lease_id"],
        "producer_lease_generation": verifier_baseline["lease_generation"],
    }
    projection = reduce_event(
        projection, graph_event("output_record_accepted", forged, position=len(events) + 1)
    )
    resolved = resolve_verification_decision_context(projection, "planner-plan")
    boundary = resolved.execution_boundaries[0]
    assert boundary.availability == "available"
    assert boundary.candidate_record_id == candidate_id
    assert (
        boundary.producer_execution_id
        == observed[0]["execution_boundaries"][0]["producer_execution_id"]
    )
    assert boundary.producer_execution_id != verifier_executions[0]
