"""Independently read the typed control's durable evidence and committed file."""

import json
from pathlib import Path
from typing import Any

from .workspace import GradingError, _git, digest

_OUTPUT = "docs/graph-approach/decision-smoke-output.txt"


def _require_final_check(events: list[dict[str, Any]]) -> dict[str, Any]:
    checks = [
        e["payload"]
        for e in events
        if e["event_type"] == "output_record_accepted"
        and e["payload"]["record_type"] == "check_result"
        and e["payload"]["value"].get("command_binding") == "dynamic_feature_acceptance"
    ]
    if len(checks) != 1:
        raise GradingError("missing or duplicate final check receipt")
    return checks[0]


def inspect_control(events_path: Path) -> dict[str, Any]:
    events = json.loads(events_path.read_bytes())
    check = _require_final_check(events)
    value = check["value"]
    if value["status"] != "passed" or value["exit_code"] != 0:
        raise GradingError("final command did not pass")
    (audit,) = [
        e["payload"]
        for e in events
        if e["event_type"] == "output_record_accepted"
        and e["payload"]["record_type"] == "verification_report"
        and check["record_id"] in e["payload"]["provenance"]["evaluated_record_ids"]
    ]
    (state,) = [
        e["payload"]
        for e in events
        if e["event_type"] == "file_state_accepted"
        and e["payload"]["snapshot_id"] == value["execution_snapshot_id"]
    ]
    closed = [
        e["payload"]["accepted_candidate_id"]
        for e in events
        if e["event_type"] == "task_unit_closed"
    ]
    (file,) = (events_path.parent / "worktrees").glob(f"*/{_OUTPUT}")
    checkout = file.parents[2]
    commit = _git(checkout, "rev-parse", "HEAD").decode().strip()
    tree = _git(checkout, "rev-parse", f"{commit}^{{tree}}").decode().strip()
    content = _git(checkout, "cat-file", "blob", f"{commit}:{_OUTPUT}")
    if (
        closed != ["candidate-core-2", "candidate-api-1"]
        or closed != value["candidate_record_ids"]
        or audit["outcome"] != "passed"
        or state["record_id"] not in audit["provenance"]["file_state_record_ids"]
        or events[-1]["payload"]["to_state"] != "completed"
        or tree != state["git"]["tree_sha"]
        or content != file.read_bytes()
        or content
        != f"decision-smoke: header\ndecision-smoke: core\n{state['producer_node_id']}: decision-smoke\n".encode()
    ):
        raise GradingError("typed control commit disagrees with its final check or review")
    # Retain the completed lifecycle while deleting only the required result.
    try:
        _require_final_check([e for e in events if e["payload"] is not check])
    except GradingError:
        return {
            "run_id": events[-1]["run_id"],
            "position": events[-1]["position"],
            "commit": commit,
            "tree": tree,
            "output_sha256": digest(content),
            "accepted": closed,
            "final_check": check["record_id"],
            "audit": audit["record_id"],
            "missing_check_rejected": True,
        }
    raise GradingError("completed despite missing final check")
