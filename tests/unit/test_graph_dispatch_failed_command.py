"""Exact no-start authority and replay behavior for dispatch_failed."""

from typing import Any

import pytest

from orchestrator.graph import (
    FailureRecord,
    boundary_manifest_hash,
    leases_view,
    node_states_view,
    output_record_payloads_view,
)
from tests.unit.test_graph_commands import _apply, _event, _leased_lease_events, _project

pytestmark = pytest.mark.graph_qualification


def _payload() -> dict[str, Any]:
    return {
        "node_id": "worker-1",
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "Agent not found: deleted-builder",
        "error_class": "agent_binding_missing",
    }


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("node_id", "wrong-node", "node_incompatible"),
        ("lease_id", "wrong-lease", "unknown lease"),
        ("execution_id", "wrong-execution", "execution_incompatible"),
        ("lease_generation", 2, "generation_incompatible"),
    ],
)
def test_dispatch_failure_rejects_incompatible_lease_identity(
    field: str, value: Any, reason: str
) -> None:
    emitted = _apply(_leased_lease_events(), "dispatch_failed", {**_payload(), field: value})
    assert [(event.event_type, event.payload["reason"]) for event in emitted] == [
        ("command_rejected", reason)
    ]


def test_dispatch_failure_keeps_cause_without_runtime_death_and_redelivery_cannot_revive() -> None:
    history = _leased_lease_events()
    emitted = _apply(history, "dispatch_failed", _payload())
    assert [event.event_type for event in emitted] == [
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    history.extend(
        event.model_copy(update={"position": index}) for index, event in enumerate(emitted, start=3)
    )
    replayed = _project(history)
    assert node_states_view(replayed)["worker-1"] == "failed"
    assert leases_view(replayed)["lease-1"].state == "revoked"
    record = output_record_payloads_view(replayed)["failure-worker-1-lease-1"]
    assert isinstance(record, FailureRecord)
    assert record.value.reason == _payload()["reason"]
    assert record.value.retryable is False
    repeated = _apply(history, "dispatch_failed", _payload())
    assert [event.event_type for event in repeated] == ["command_rejected"]
    assert repeated[0].payload["reason"] == "lease not active"


def test_dispatch_failure_cannot_replace_started_runner_recovery() -> None:
    history = _leased_lease_events()
    history.append(
        _event(
            "node_state_changed",
            {
                "node_id": "worker-1",
                "new_state": "running",
                "trigger": "runtime_start_acknowledged",
            },
            3,
        )
    )
    emitted = _apply(history, "dispatch_failed", _payload())
    assert emitted[0].event_type == "command_rejected"
    assert emitted[0].payload["reason"] == "execution already started"


def test_dispatch_failure_cannot_replace_captured_baseline_recovery() -> None:
    history = _leased_lease_events()
    history.append(
        _event(
            "runner_baseline_recorded",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "execution_id": "exec-1",
                "lease_generation": 1,
                "baseline_snapshot_id": "baseline-1",
                "baseline_tree_sha": "a" * 40,
                "entries": [],
                "boundary_hash": boundary_manifest_hash("a" * 40, []),
            },
            3,
        )
    )
    emitted = _apply(history, "dispatch_failed", _payload())
    assert emitted[0].event_type == "command_rejected"
    assert emitted[0].payload["reason"] == "execution already started"


@pytest.mark.parametrize("state", ["paused", "cancelled", "failed"])
def test_dispatch_failure_cannot_advance_stopped_graph(state: str) -> None:
    history = _leased_lease_events()
    history.append(_event("run_lifecycle_changed", {"to_state": state}, 3))
    emitted = _apply(history, "dispatch_failed", _payload())
    assert emitted[0].event_type == "command_rejected"
    assert emitted[0].payload["reason"] == "run not active"
